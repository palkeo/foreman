"""Ephemeral Certificate Authority for MITM TLS interception.

Regenerated every time foreman runs.  Per-domain leaf certificates are
cached in memory and generated on demand.  Thread-safe.
"""

from __future__ import annotations

import logging
import ssl
import tempfile
import threading
from datetime import UTC, datetime, timedelta

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

logger = logging.getLogger(__name__)

# Container path where the CA cert is pushed.
CA_CONTAINER_PATH = "/usr/local/share/ca-certificates/foreman-ca.crt"

# Backdate notBefore by this amount to tolerate clock skew between host and
# nested containers (avoids "certificate is not yet valid" errors).
_NOT_BEFORE_SKEW = timedelta(seconds=30)

# Certificates are ephemeral — keep validity short.  Session containers are
# short-lived; a session lasting more than a week would be… not how it's
# intended to be used.
_NOT_AFTER_DELAY = timedelta(days=7)

# X.520 limits CommonName to 64 characters (ub-common-name-length).
# The ``cryptography`` library enforces this and raises ``ValueError``
# for longer strings.  Some legitimate domains exceed 64 characters
# (e.g. ``prod-registry-k8s-io-<region>.s3.dualstack.<region>.amazonaws.com``
# is 67+ chars).  Modern TLS clients match hostnames against the SAN
# extension (which has no length limit), not CN, so truncating CN is safe.
_MAX_CN_LENGTH = 64


class CertificateAuthority:
    """Self-signed CA that generates per-domain TLS certificates on demand.

    The CA key and cert are generated fresh every time and kept in memory.
    Temporary files are used only when ``ssl.SSLContext`` needs a filesystem
    path (for ``load_cert_chain``).

    Per-domain leaf certs are cached in memory.
    Thread-safe: multiple CONNECT handlers may request certs concurrently.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._domain_cache: dict[str, tuple[rsa.RSAPrivateKey, x509.Certificate]] = {}
        self._ca_key: rsa.RSAPrivateKey
        self._ca_cert: x509.Certificate
        self._create_ca()

    # -- public API ----------------------------------------------------------

    @property
    def ca_cert_pem(self) -> bytes:
        """Return the CA certificate in PEM format (for pushing into containers)."""
        return self._ca_cert.public_bytes(serialization.Encoding.PEM)

    def get_domain_cert(
        self,
        domain: str,
    ) -> tuple[rsa.RSAPrivateKey, x509.Certificate]:
        """Return (key, cert) for *domain*, generating and caching if needed."""
        # Fast path: check cache under lock.
        with self._lock:
            cached = self._domain_cache.get(domain)
            if cached is not None:
                return cached

        # Slow path: generate outside the lock so concurrent requests for
        # *other* domains are not blocked by RSA key generation.
        pair = self._generate_domain_cert(domain)

        # Re-check: another thread may have generated the same domain cert
        # while we were working.  First writer wins; discard our duplicate.
        with self._lock:
            existing = self._domain_cache.get(domain)
            if existing is not None:
                return existing
            self._domain_cache[domain] = pair
            return pair

    def get_server_ssl_context(self, domain: str) -> ssl.SSLContext:
        """Build an ``ssl.SSLContext`` suitable for wrapping the client socket.

        The context presents a leaf cert for *domain* signed by the CA.
        """
        key, cert = self.get_domain_cert(domain)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        # Write cert/key to temp files — SSLContext.load_cert_chain needs
        # filesystem paths.  Files are deleted automatically on close.
        with (
            tempfile.NamedTemporaryFile(suffix=".pem", mode="wb") as cf,
            tempfile.NamedTemporaryFile(suffix=".key", mode="wb") as kf,
        ):
            cf.write(cert.public_bytes(serialization.Encoding.PEM))
            cf.flush()
            kf.write(
                key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
            )
            kf.flush()
            ctx.load_cert_chain(certfile=cf.name, keyfile=kf.name)
        return ctx

    # -- internals -----------------------------------------------------------

    def _create_ca(self) -> None:
        """Generate a fresh CA key and certificate (in memory only)."""
        logger.info("Generating ephemeral Foreman MITM CA")
        self._ca_key = rsa.generate_private_key(
            public_exponent=65537,
            key_size=2048,
        )
        name = x509.Name(
            [
                x509.NameAttribute(NameOID.COMMON_NAME, "Foreman MITM CA"),
                x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Foreman"),
            ]
        )
        now = datetime.now(tz=UTC)
        ca_public_key = self._ca_key.public_key()
        self._ca_cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(ca_public_key)
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - _NOT_BEFORE_SKEW)
            .not_valid_after(now + _NOT_AFTER_DELAY)
            .add_extension(
                x509.BasicConstraints(ca=True, path_length=0),
                critical=True,
            )
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    key_cert_sign=True,
                    crl_sign=True,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            # SKI on the CA is required so leaf certs can reference it via
            # AuthorityKeyIdentifier (AKI).  Python's ssl.create_default_context()
            # enables VERIFY_X509_STRICT, which makes OpenSSL reject leaf certs
            # missing AKI.  Most other TLS clients (curl, Go, Node) don't enable
            # strict mode so they accept certs without AKI — but Python's
            # http.client does, which breaks foreman-in-foreman: the inner
            # foreman's relay.py uses HTTPSConnection to tunnel through the
            # outer foreman's MITM proxy and validates the MITM leaf certs.
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(ca_public_key),
                critical=False,
            )
            .sign(self._ca_key, hashes.SHA256())
        )

    def _generate_domain_cert(
        self,
        domain: str,
    ) -> tuple[rsa.RSAPrivateKey, x509.Certificate]:
        """Generate a leaf certificate for *domain* signed by the CA."""
        key = rsa.generate_private_key(
            public_exponent=65537,
            key_size=2048,
        )
        now = datetime.now(tz=UTC)

        # Truncate CN if the domain exceeds the X.520 64-character limit.
        # Hostname matching uses the SAN extension (no length limit), not CN.
        if len(domain) > _MAX_CN_LENGTH:
            cn = domain[:_MAX_CN_LENGTH]
            logger.debug(
                "CN truncated for %s (%d chars > %d)",
                domain,
                len(domain),
                _MAX_CN_LENGTH,
            )
        else:
            cn = domain

        cert = (
            x509.CertificateBuilder()
            .subject_name(
                x509.Name(
                    [
                        x509.NameAttribute(NameOID.COMMON_NAME, cn),
                    ]
                )
            )
            .issuer_name(self._ca_cert.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - _NOT_BEFORE_SKEW)
            .not_valid_after(now + _NOT_AFTER_DELAY)
            .add_extension(
                x509.SubjectAlternativeName([x509.DNSName(domain)]),
                critical=False,
            )
            .add_extension(
                x509.BasicConstraints(ca=False, path_length=None),
                critical=True,
            )
            # AKI links the leaf back to the CA's SubjectKeyIdentifier.
            # Required by Python's VERIFY_X509_STRICT — see comment in _create_ca().
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(
                    self._ca_key.public_key()
                ),
                critical=False,
            )
            .sign(self._ca_key, hashes.SHA256())
        )
        logger.debug("Generated leaf cert for %s", domain)
        return key, cert


# Module-level CA instance — shared across all sessions.
# Lazily initialised on first use (see ``get_ca()``).
_ca: CertificateAuthority | None = None


def get_ca() -> CertificateAuthority:
    """Return the shared CertificateAuthority, creating it on first call."""
    global _ca
    if _ca is None:
        _ca = CertificateAuthority()
    return _ca
