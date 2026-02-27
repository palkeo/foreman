"""Tests for the MITM TLS certificate authority."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta

from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from foreman.proxy import CertificateAuthority
from foreman.proxy.ca import _NOT_BEFORE_SKEW


class TestCertificateAuthority:
    def test_ca_creation(self):
        ca = CertificateAuthority()
        assert ca.ca_cert_pem is not None
        assert b"BEGIN CERTIFICATE" in ca.ca_cert_pem

    def test_ca_is_ephemeral(self):
        """Each CertificateAuthority instance generates a fresh CA."""
        ca1 = CertificateAuthority()
        ca2 = CertificateAuthority()
        # Different instances should have different CAs
        assert ca1.ca_cert_pem != ca2.ca_cert_pem

    def test_ca_cert_is_valid_x509(self):
        ca = CertificateAuthority()
        cert = x509.load_pem_x509_certificate(ca.ca_cert_pem)
        assert cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == (
            "Foreman MITM CA"
        )
        # Is a CA cert
        bc = cert.extensions.get_extension_for_class(x509.BasicConstraints)
        assert bc.value.ca is True

    def test_domain_cert_generation(self):
        ca = CertificateAuthority()
        key, cert = ca.get_domain_cert("pypi.org")

        assert isinstance(key, rsa.RSAPrivateKey)
        assert cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == (
            "pypi.org"
        )

        # Not a CA
        bc = cert.extensions.get_extension_for_class(x509.BasicConstraints)
        assert bc.value.ca is False

        # Has SAN
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
        dns_names = san.value.get_values_for_type(x509.DNSName)
        assert "pypi.org" in dns_names

    def test_domain_cert_signed_by_ca(self):
        ca = CertificateAuthority()
        ca_cert = x509.load_pem_x509_certificate(ca.ca_cert_pem)
        _, leaf = ca.get_domain_cert("example.com")

        # Verify issuer matches CA subject
        assert leaf.issuer == ca_cert.subject

    def test_domain_cert_caching(self):
        ca = CertificateAuthority()
        pair1 = ca.get_domain_cert("pypi.org")
        pair2 = ca.get_domain_cert("pypi.org")
        assert pair1 is pair2  # exact same object, not regenerated

    def test_different_domains_get_different_certs(self):
        ca = CertificateAuthority()
        _, cert1 = ca.get_domain_cert("pypi.org")
        _, cert2 = ca.get_domain_cert("crates.io")
        assert cert1.serial_number != cert2.serial_number

    def test_thread_safety(self):
        """Multiple threads requesting certs concurrently should not crash."""
        ca = CertificateAuthority()
        domains = [f"domain-{i}.example.com" for i in range(20)]
        results: dict[str, tuple] = {}
        errors: list[Exception] = []

        def worker(domain: str) -> None:
            try:
                results[domain] = ca.get_domain_cert(domain)
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(d,)) for d in domains]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors
        assert len(results) == 20
        # Each domain got a unique cert
        serials = {cert.serial_number for _, cert in results.values()}
        assert len(serials) == 20

    def test_ca_cert_not_before_is_backdated(self):
        """CA cert notBefore should be backdated to tolerate clock skew."""
        ca = CertificateAuthority()
        cert = x509.load_pem_x509_certificate(ca.ca_cert_pem)
        now = datetime.now(tz=UTC)
        # notBefore should be at least _NOT_BEFORE_SKEW in the past (with
        # a small tolerance for test execution time).
        assert cert.not_valid_before_utc <= now - _NOT_BEFORE_SKEW + timedelta(
            seconds=5
        )

    def test_leaf_cert_not_before_is_backdated(self):
        """Leaf cert notBefore should be backdated to tolerate clock skew."""
        ca = CertificateAuthority()
        _, leaf = ca.get_domain_cert("example.com")
        now = datetime.now(tz=UTC)
        assert leaf.not_valid_before_utc <= now - _NOT_BEFORE_SKEW + timedelta(
            seconds=5
        )

    def test_ssl_context(self):
        ca = CertificateAuthority()
        ctx = ca.get_server_ssl_context("test.example.com")
        # Should be a valid SSL context (server side)
        import ssl

        assert isinstance(ctx, ssl.SSLContext)
