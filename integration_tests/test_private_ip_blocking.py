"""Integration test: private IP blocking in the HTTP proxy.

Starts an HTTPS server on 0.0.0.0:1234 (using a cert signed by the
foreman MITM CA) and verifies that the proxy correctly blocks or allows
requests to private/loopback addresses depending on:

- **target**: bridge_ip, localhost, or 127.0.0.1
- **proxy**: HTTPS_PROXY set (request goes through the foreman proxy)
  or unset (curl connects directly)
- **internet**: True or False
- **rule**: explicit allowlist rule for the target, or no rule

Expected behaviour (HTTPS_PROXY set — through the proxy):

    target     | internet | rule | result | reason
    -----------|----------|------|--------|-------
    bridge_ip  | True     | no   | BLOCK  | private IP detected
    bridge_ip  | True     | yes  | ALLOW  | rule bypasses private IP check
    bridge_ip  | False    | no   | BLOCK  | no rule, internet=False
    bridge_ip  | False    | yes  | ALLOW  | rule allows
    localhost  | True     | no   | BLOCK  | resolves to 127.0.0.1 (private)
    localhost  | True     | yes  | ALLOW  | rule bypasses private IP check
    localhost  | False    | no   | BLOCK  | no rule, internet=False
    localhost  | False    | yes  | ALLOW  | rule allows
    127.0.0.1  | True     | no   | BLOCK  | private IP detected
    127.0.0.1  | True     | yes  | ALLOW  | rule bypasses private IP check
    127.0.0.1  | False    | no   | BLOCK  | no rule, internet=False
    127.0.0.1  | False    | yes  | ALLOW  | rule allows

Expected behaviour (HTTPS_PROXY unset — direct connection):

    target     | internet | result | reason
    -----------|----------|--------|-------
    bridge_ip  | True     | ALLOW  | direct TLS to host, MITM CA trusted
    bridge_ip  | False    | ALLOW  | ACL allows bridge_ip, MITM CA trusted
    localhost  | True     | FAIL   | container's own loopback, nothing there
    localhost  | False    | FAIL   | container's own loopback, nothing there
    127.0.0.1  | True     | FAIL   | container's own loopback, nothing there
    127.0.0.1  | False    | FAIL   | container's own loopback, nothing there

Requires:
- Incus installed and accessible.
- A stopped container named 'foreman-template-anthropic'.
"""

from __future__ import annotations

import contextlib
import logging
import os
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import MagicMock

import pytest
from fake_integration import FakeIntegration

from foreman import incus
from foreman.api import start_api_server
from foreman.config import (
    Config,
    HttpProxyConfig,
    HttpProxyRule,
    IncusConfig,
    ProfileConfig,
    ServerConfig,
)
from foreman.proxy.ca import get_ca
from foreman.session import Session, SessionManager, setup_instance

logger = logging.getLogger(__name__)

TEMPLATE_NAME = "foreman-template-anthropic"
TEST_PORT = 1234


# ---------------------------------------------------------------------------
# HTTPS test server
# ---------------------------------------------------------------------------


class _OKHandler(BaseHTTPRequestHandler):
    """Returns ``200 OK`` with body ``OK``."""

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        pass


@contextlib.contextmanager
def _https_server(sans: list[str]):
    """Start an HTTPS server on ``0.0.0.0:TEST_PORT``.

    The TLS certificate is signed by the foreman MITM CA and includes
    *sans* as Subject Alternative Names (so it's valid for all target
    hostnames we test with).

    The MITM CA is also installed into the **host** system trust store
    so the proxy's upstream TLS connections (which use
    ``load_default_certs()``) trust our server.
    """
    ca = get_ca()

    # Generate a cert with all SANs.  Use the first SAN as the "main"
    # domain for get_server_ssl_context, but we need all SANs in the cert.
    # get_server_ssl_context only puts one domain in the cert, so we
    # build the SSL context manually with a multi-SAN cert.
    import datetime
    import ipaddress as ipaddr
    import ssl

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, sans[0])])

    san_entries: list[x509.GeneralName] = []
    for name in sans:
        try:
            san_entries.append(x509.IPAddress(ipaddr.ip_address(name)))
        except ValueError:
            san_entries.append(x509.DNSName(name))

    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(ca._ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca._ca_key.public_key()),
            critical=False,
        )
        .sign(ca._ca_key, hashes.SHA256())
    )

    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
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
        server_ctx.load_cert_chain(certfile=cf.name, keyfile=kf.name)

    httpd = HTTPServer(("0.0.0.0", TEST_PORT), _OKHandler)
    httpd.socket = server_ctx.wrap_socket(httpd.socket, server_side=True)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    # Write the test CA cert to a temp file and point SSL_CERT_FILE at it
    # so the proxy's upstream TLS connections trust our test server.
    # Also unset HTTPS_PROXY so the proxy connects directly to our local
    # test server instead of routing through the outer foreman.
    with tempfile.NamedTemporaryFile(suffix=".pem", delete=False) as ca_file:
        ca_file.write(ca.ca_cert_pem)
        ca_file_path = ca_file.name

    saved_env: dict[str, str | None] = {}
    proxy_vars = ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy")
    try:
        for var in ("SSL_CERT_FILE", *proxy_vars):
            saved_env[var] = os.environ.get(var)
        os.environ["SSL_CERT_FILE"] = ca_file_path
        for var in proxy_vars:
            os.environ.pop(var, None)

        yield
    finally:
        for var, val in saved_env.items():
            if val is not None:
                os.environ[var] = val
            else:
                os.environ.pop(var, None)
        httpd.shutdown()
        os.unlink(ca_file_path)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _get_bridge_ip() -> str:
    bridge = incus.get_template_bridge(TEMPLATE_NAME)
    return incus.get_bridge_ip(bridge)


def _curl(container_name, target_host, env=None):
    """Run curl inside the container.  Returns True on HTTP 200.

    Uses ``-k`` because the MITM proxy cert for IP-address targets uses
    a ``DNSName`` SAN (ca.py doesn't emit ``IPAddress`` SANs yet), which
    curl rejects.  We're testing proxy blocking, not cert validation.
    """
    result = incus.exec_command(
        container_name,
        [
            "curl",
            "-sfk",
            "--max-time",
            "5",
            f"https://{target_host}:{TEST_PORT}/",
        ],
        env=env or {},
        timeout=15,
    )
    logger.info(
        "curl https://%s:%d/ -> rc=%d stdout=%s stderr=%s",
        target_host,
        TEST_PORT,
        result.returncode,
        result.stdout[:200],
        result.stderr[:200],
    )
    return result.returncode == 0


# ---------------------------------------------------------------------------
# Test: through the proxy (HTTPS_PROXY set)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("internet", [True, False], ids=["internet", "no-internet"])
def test_private_ip_blocking_through_proxy(internet):
    """Verify the proxy blocks/allows requests to private IPs.

    For each (target, rule) combination, checks that:
    - Without a rule: blocked (private IP or internet=False)
    - With a rule: allowed (rule bypasses private IP check)
    """
    bridge_ip = _get_bridge_ip()
    targets = {
        "bridge_ip": bridge_ip,
        "localhost": "localhost",
        "127.0.0.1": "127.0.0.1",
    }

    with _https_server(sans=[bridge_ip, "localhost", "127.0.0.1"]):
        integration = FakeIntegration()
        session_manager = SessionManager()
        api_server = start_api_server(session_manager, 0)
        api_port = api_server.server_address[1]

        container_name = None
        try:
            profile = ProfileConfig(
                name="test",
                template=TEMPLATE_NAME,
                internet=internet,
                max_runtime=60,
            )
            config = Config(
                profiles={"test": profile},
                integrations=[],
                incus=IncusConfig(timeout=60),
                server=ServerConfig(port=api_port),
            )
            session = Session(
                name="test-pip",
                key=("test",),
                reply_handle=None,
                integration=integration,
                profile=profile,
                audit_log=MagicMock(),
            )
            session_manager.register(session)
            container_name = session.container_name

            setup_instance(session, config)

            proxy_url = f"http://{session.secret}:x@{bridge_ip}:{api_port}"
            env = {"HTTPS_PROXY": proxy_url, "https_proxy": proxy_url}

            for label, target_host in targets.items():
                # --- No rule: should be blocked ---
                profile.http_proxy = HttpProxyConfig()
                ok = _curl(container_name, target_host, env=env)
                assert not ok, (
                    f"{label} internet={internet} no-rule: expected BLOCK, got success"
                )

                # --- With rule: should be allowed ---
                profile.http_proxy = HttpProxyConfig(
                    rules=(HttpProxyRule(domain_glob=target_host),)
                )
                ok = _curl(container_name, target_host, env=env)
                assert ok, (
                    f"{label} internet={internet} with-rule: "
                    f"expected ALLOW, got failure"
                )

        finally:
            if container_name:
                with contextlib.suppress(Exception):
                    incus.delete_instance(container_name)
            api_server.shutdown()


# ---------------------------------------------------------------------------
# Test: direct connection (HTTPS_PROXY unset)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("internet", [True, False], ids=["internet", "no-internet"])
def test_private_ip_direct_access(internet):
    """Verify direct access (no proxy) to private IPs.

    Without HTTPS_PROXY, curl connects directly from inside the
    container.  The test server runs on the host (0.0.0.0:1234):
    - bridge_ip:1234 reaches the host → success (MITM CA trusted)
    - localhost/127.0.0.1:1234 is the container's own loopback → refused
    """
    bridge_ip = _get_bridge_ip()

    with _https_server(sans=[bridge_ip, "localhost", "127.0.0.1"]):
        integration = FakeIntegration()
        session_manager = SessionManager()
        api_server = start_api_server(session_manager, 0)
        api_port = api_server.server_address[1]

        container_name = None
        try:
            profile = ProfileConfig(
                name="test",
                template=TEMPLATE_NAME,
                internet=internet,
                max_runtime=60,
            )
            config = Config(
                profiles={"test": profile},
                integrations=[],
                incus=IncusConfig(timeout=60),
                server=ServerConfig(port=api_port),
            )
            session = Session(
                name="test-pip",
                key=("test",),
                reply_handle=None,
                integration=integration,
                profile=profile,
                audit_log=MagicMock(),
            )
            session_manager.register(session)
            container_name = session.container_name

            setup_instance(session, config)

            # bridge_ip: server is on the host, reachable via bridge.
            # The MITM CA is trusted inside the container and the cert
            # has bridge_ip as a SAN, so TLS succeeds.
            ok = _curl(container_name, bridge_ip)
            assert ok, (
                f"direct bridge_ip internet={internet}: "
                f"expected ALLOW (host reachable via bridge)"
            )

            # localhost / 127.0.0.1: container's own loopback — nothing
            # listening on TEST_PORT → connection refused.
            for target in ("localhost", "127.0.0.1"):
                ok = _curl(container_name, target)
                assert not ok, (
                    f"direct {target} internet={internet}: "
                    f"expected FAIL (container loopback, nothing listening)"
                )

        finally:
            if container_name:
                with contextlib.suppress(Exception):
                    incus.delete_instance(container_name)
            api_server.shutdown()
