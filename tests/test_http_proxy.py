"""Tests for the proxy allowlist, relay, and handlers."""

from __future__ import annotations

import http.client
import ssl
from unittest.mock import MagicMock, call, patch

import pytest

from foreman.capabilities import RequestContext, SetupContext, build_capabilities
from foreman.config import (
    Config,
    HttpProxyConfig,
    HttpProxyRule,
    IncusConfig,
    ProfileConfig,
    ServerConfig,
)
from foreman.proxy.allowlist import (
    HostResolutionError,
    is_private_ip,
    match_rule,
    resolve_host,
    validate_tunnel_request,
)
from foreman.proxy.handlers import handle_plain_http_proxy
from foreman.proxy.relay import (
    ALLOWED_REQUEST_HEADERS,
    RawSocketWriter,
    forward_and_stream,
    read_http_request,
)
from foreman.session import Session


@pytest.fixture(autouse=True)
def _mock_relay_resolve_host():
    """Prevent real DNS resolution in relay.forward_and_stream.

    Tests that explicitly mock resolve_host override this fixture.
    """
    with patch(
        "foreman.proxy.relay.resolve_host",
        return_value={"93.184.216.34"},
    ):
        yield


def _make_config() -> Config:
    return Config(
        profiles={
            "sandbox": ProfileConfig(
                template="test-template",
                capabilities={
                    "anthropic": {"type": "anthropic", "api_key": "fake-key"},
                },
            ),
        },
        integrations=[],
        incus=IncusConfig(timeout=10),
        server=ServerConfig(port=9999),
    )


def _make_session(profile=None) -> Session:
    return Session(
        name="test-1",
        key=("s", "t"),
        reply_handle={"type": "stream"},
        integration=MagicMock(),
        profile=profile or ProfileConfig(template="test-template"),
        audit_log=MagicMock(),
    )


def _make_ctx(session=None, config=None) -> SetupContext:
    session = session or _make_session()
    session.api_base = "http://10.0.0.1:9999"
    config = config or _make_config()
    return SetupContext(
        bridge_ip="10.0.0.1",
        session=session,
        config=config,
    )


def _make_request_ctx(
    host: str = "example.com",
    port: int = 443,
    method: str = "GET",
    path: str = "/",
    headers: dict[str, str] | None = None,
    body: bytes = b"",
    resolved_addrs: set[str] | None = None,
) -> RequestContext:
    if resolved_addrs is None:
        resolved_addrs = {"93.184.216.34"}
    return RequestContext(
        session=MagicMock(),
        method=method,
        path=path,
        headers=headers if headers is not None else {},
        body=body,
        host=host,
        port=port,
        resolved_addrs=resolved_addrs,
    )


# ---------------------------------------------------------------------------
# Tests: match_rule (allowlist checking)
# ---------------------------------------------------------------------------


class TestMatchRule:
    def test_empty_allowlist(self):
        config = HttpProxyConfig(rules=())
        assert match_rule(config, "pypi.org", "GET", "/") is None

    def test_domain_match(self):
        config = HttpProxyConfig(rules=(HttpProxyRule(domain_glob="pypi.org"),))
        assert match_rule(config, "pypi.org", "GET", "/simple/") is not None
        assert match_rule(config, "evil.com", "GET", "/simple/") is None

    def test_multiple_domains(self):
        config = HttpProxyConfig(
            rules=(
                HttpProxyRule(domain_glob="pypi.org"),
                HttpProxyRule(domain_glob="files.pythonhosted.org"),
            )
        )
        assert match_rule(config, "pypi.org", "GET", "/simple/") is not None
        assert match_rule(config, "files.pythonhosted.org", "GET", "/pkg") is not None
        assert match_rule(config, "evil.com", "GET", "/") is None

    def test_path_regex_filter(self):
        config = HttpProxyConfig(
            rules=(
                HttpProxyRule(
                    domain_glob="pypi.org",
                    path_regex=r"/simple/.*",
                ),
            )
        )
        assert match_rule(config, "pypi.org", "GET", "/simple/flask/") is not None
        assert match_rule(config, "pypi.org", "GET", "/admin/") is None
        assert match_rule(config, "pypi.org", "GET", "") is None

    def test_method_filter(self):
        config = HttpProxyConfig(
            rules=(
                HttpProxyRule(
                    domain_glob="pypi.org",
                    methods=frozenset({"GET"}),
                ),
            )
        )
        assert match_rule(config, "pypi.org", "GET", "/simple/") is not None
        assert match_rule(config, "pypi.org", "POST", "/simple/") is None

    def test_default_methods_get_head(self):
        """Default methods are GET and HEAD only."""
        config = HttpProxyConfig(rules=(HttpProxyRule(domain_glob="pypi.org"),))
        assert match_rule(config, "pypi.org", "GET", "/anything") is not None
        assert match_rule(config, "pypi.org", "HEAD", "/anything") is not None
        assert match_rule(config, "pypi.org", "POST", "/anything") is None
        assert match_rule(config, "pypi.org", "DELETE", "/anything") is None

    def test_empty_methods_allows_all(self):
        """Explicitly passing empty methods allows all HTTP methods."""
        config = HttpProxyConfig(
            rules=(HttpProxyRule(domain_glob="pypi.org", methods=[]),)
        )
        assert match_rule(config, "pypi.org", "GET", "/anything") is not None
        assert match_rule(config, "pypi.org", "POST", "/anything") is not None
        assert match_rule(config, "pypi.org", "DELETE", "/anything") is not None

    def test_default_path_regex_allows_all_nonempty_paths(self):
        """Default path_regex (.+) allows any non-empty path."""
        config = HttpProxyConfig(rules=(HttpProxyRule(domain_glob="pypi.org"),))
        assert match_rule(config, "pypi.org", "GET", "/simple/") is not None
        assert match_rule(config, "pypi.org", "GET", "/admin/") is not None
        assert match_rule(config, "pypi.org", "GET", "") is None

    def test_method_case_insensitive(self):
        config = HttpProxyConfig(
            rules=(
                HttpProxyRule(
                    domain_glob="pypi.org",
                    methods=frozenset({"GET"}),
                ),
            )
        )
        assert match_rule(config, "pypi.org", "get", "/") is not None
        assert match_rule(config, "pypi.org", "Get", "/") is not None

    def test_path_regex_match(self):
        config = HttpProxyConfig(
            rules=(
                HttpProxyRule(
                    domain_glob="github.com",
                    path_regex=r"/\w+/\w+/git-upload-pack",
                    methods=["POST"],
                ),
            )
        )
        path = "/user/repo/git-upload-pack"
        assert match_rule(config, "github.com", "POST", path) is not None
        bad = "/user/repo/info/refs"
        assert match_rule(config, "github.com", "POST", bad) is None

    def test_path_regex_fullmatch(self):
        """path_regex uses fullmatch — partial matches do not pass."""
        config = HttpProxyConfig(
            rules=(
                HttpProxyRule(
                    domain_glob="github.com",
                    path_regex=r"/foo",
                ),
            )
        )
        assert match_rule(config, "github.com", "GET", "/foo") is not None
        assert match_rule(config, "github.com", "GET", "/foo/bar") is None
        assert match_rule(config, "github.com", "GET", "/prefix/foo") is None

    def test_path_regex_with_methods(self):
        config = HttpProxyConfig(
            rules=(
                HttpProxyRule(
                    domain_glob="github.com",
                    path_regex=r"/\w+/\w+/git-upload-pack",
                    methods=frozenset({"POST"}),
                ),
            )
        )
        path = "/user/repo/git-upload-pack"
        assert match_rule(config, "github.com", "POST", path) is not None
        assert match_rule(config, "github.com", "GET", path) is None

    def test_returns_matching_rule_object(self):
        """match_rule returns the actual rule object, not just a boolean."""
        rule = HttpProxyRule(domain_glob="pypi.org")
        config = HttpProxyConfig(rules=(rule,))
        result = match_rule(config, "pypi.org", "GET", "/simple/")
        assert result is rule

    def test_returns_first_matching_rule(self):
        rule1 = HttpProxyRule(domain_glob="pypi.org", path_regex=r"/simple/.*")
        rule2 = HttpProxyRule(domain_glob="pypi.org", path_regex=r"/.+")
        config = HttpProxyConfig(rules=(rule1, rule2))
        result = match_rule(config, "pypi.org", "GET", "/simple/flask/")
        assert result is rule1

    def test_rule_extra_headers_accessible(self):
        """match_rule returns the rule so callers can access extra_headers."""
        rule = HttpProxyRule(
            domain_glob="api.example.com",
            extra_headers=frozenset({"authorization", "x-api-key"}),
        )
        config = HttpProxyConfig(rules=(rule,))
        result = match_rule(config, "api.example.com", "GET", "/data")
        assert result is not None
        assert result.extra_headers == frozenset({"authorization", "x-api-key"})

    def test_extra_headers_list_converted_to_frozenset(self):
        """HttpProxyRule accepts a list for extra_headers and lowercases it."""
        rule = HttpProxyRule(
            domain_glob="example.com",
            extra_headers=["Authorization", "X-Api-Key"],
        )
        assert rule.extra_headers == frozenset({"authorization", "x-api-key"})

    def test_invalid_path_regex_rejected(self):
        """Invalid regex raises ValueError at construction time."""
        with pytest.raises(ValueError, match="invalid path_regex"):
            HttpProxyRule(
                domain_glob="example.com",
                path_regex=r"[invalid",
            )


# ---------------------------------------------------------------------------
# Tests: validate_tunnel_request (anti-smuggling)
# ---------------------------------------------------------------------------


class TestValidateTunnelRequest:
    def test_valid_request(self):
        headers = [("Host", "pypi.org"), ("Content-Length", "0")]
        assert validate_tunnel_request("GET", "/simple/", headers, "pypi.org") is None

    def test_valid_no_host_header(self):
        """Missing Host header is allowed (we use CONNECT target anyway)."""
        assert validate_tunnel_request("GET", "/", [], "pypi.org") is None

    def test_absolute_form_http(self):
        err = validate_tunnel_request("GET", "http://evil.com/", [], "pypi.org")
        assert err is not None
        assert "Absolute-form" in err

    def test_absolute_form_https(self):
        err = validate_tunnel_request("GET", "https://evil.com/", [], "pypi.org")
        assert err is not None
        assert "Absolute-form" in err

    def test_host_mismatch(self):
        headers = [("Host", "evil.com")]
        err = validate_tunnel_request("GET", "/", headers, "pypi.org")
        assert err is not None
        assert "does not match" in err

    def test_host_with_port_matches(self):
        headers = [("Host", "pypi.org:443")]
        assert validate_tunnel_request("GET", "/", headers, "pypi.org") is None

    def test_duplicate_host_headers(self):
        headers = [("Host", "pypi.org"), ("Host", "evil.com")]
        err = validate_tunnel_request("GET", "/", headers, "pypi.org")
        assert err is not None
        assert "Duplicate Host" in err

    def test_duplicate_host_headers_same_value(self):
        """Even duplicate Host with the same value is rejected (ambiguous)."""
        headers = [("Host", "pypi.org"), ("Host", "pypi.org")]
        err = validate_tunnel_request("GET", "/", headers, "pypi.org")
        assert err is not None
        assert "Duplicate Host" in err

    def test_transfer_encoding_rejected(self):
        headers = [("Host", "pypi.org"), ("Transfer-Encoding", "chunked")]
        err = validate_tunnel_request("GET", "/", headers, "pypi.org")
        assert err is not None
        assert "Transfer-Encoding" in err

    def test_duplicate_content_length(self):
        headers = [
            ("Host", "pypi.org"),
            ("Content-Length", "10"),
            ("Content-Length", "20"),
        ]
        err = validate_tunnel_request("GET", "/", headers, "pypi.org")
        assert err is not None
        assert "Content-Length" in err

    def test_single_content_length_ok(self):
        headers = [("Host", "pypi.org"), ("Content-Length", "42")]
        assert validate_tunnel_request("POST", "/upload", headers, "pypi.org") is None

    def test_case_insensitive_headers(self):
        """Header name matching is case-insensitive."""
        headers = [("HOST", "evil.com")]
        err = validate_tunnel_request("GET", "/", headers, "pypi.org")
        assert err is not None
        assert "does not match" in err

        headers2 = [("transfer-ENCODING", "chunked")]
        err2 = validate_tunnel_request("GET", "/", headers2, "pypi.org")
        assert err2 is not None
        assert "Transfer-Encoding" in err2


# ---------------------------------------------------------------------------
# Tests: build_capabilities populates profile.http_proxy
# ---------------------------------------------------------------------------


class TestBuildCapabilitiesWithHttpProxy:
    def test_http_proxy_profile_gets_cap(self):
        hp_config = HttpProxyConfig(rules=(HttpProxyRule(domain_glob="pypi.org"),))
        profile = ProfileConfig(
            template="t",
            capabilities={
                "anthropic": {"type": "anthropic", "api_key": "fake"},
            },
            http_proxy=hp_config,
        )
        config = _make_config()
        caps = build_capabilities(profile, config)
        cap_types = [type(c).__name__ for c in caps]
        # HttpProxyCapability is no longer a capability; proxy is core infra
        assert "HttpProxyCapability" not in cap_types
        # profile.http_proxy is always populated and has rules
        assert len(profile.http_proxy.rules) > 0

    def test_no_http_proxy_when_no_capabilities(self):
        """Proxy is always-on, but rules are empty when no capabilities provide them."""
        profile = ProfileConfig(template="t")
        config = _make_config()
        caps = build_capabilities(profile, config)
        cap_types = [type(c).__name__ for c in caps]
        assert "HttpProxyCapability" not in cap_types
        # http_proxy is always present (proxy is always-on)
        # No capabilities with proxy_rules and no rulesets, so rules are empty
        assert len(profile.http_proxy.rules) == 0


# ---------------------------------------------------------------------------
# Tests: forward_and_stream (Content-Length vs chunked responses)
# ---------------------------------------------------------------------------


def _mock_response(
    status: int = 200,
    reason: str = "OK",
    headers: list[tuple[str, str]] | None = None,
    body_chunks: list[bytes] | None = None,
) -> MagicMock:
    """Create a mock http.client.HTTPResponse."""
    resp = MagicMock()
    resp.status = status
    resp.reason = reason

    if headers is None:
        headers = []
    resp.getheader = lambda name, default=None: next(
        (v for k, v in headers if k.lower() == name.lower()), default
    )
    resp.getheaders.return_value = headers

    chunks = list(body_chunks or [])
    chunk_iter = iter([*chunks, b""])
    resp.read = lambda _size=None: next(chunk_iter)

    return resp


class TestForwardAndStreamContentLength:
    """Test forward_and_stream with Content-Length responses (existing behaviour)."""

    @patch("foreman.proxy.relay.http.client.HTTPSConnection")
    def test_streams_body_with_content_length(self, mock_conn_cls):
        client_sock = MagicMock()
        writer = RawSocketWriter(client_sock)
        body = b"hello world"
        resp = _mock_response(
            headers=[("Content-Length", str(len(body)))],
            body_chunks=[body],
        )
        conn_instance = MagicMock()
        conn_instance.getresponse.return_value = resp
        mock_conn_cls.return_value = conn_instance

        ctx = _make_request_ctx(host="pypi.org", method="GET", path="/simple/")
        status, total, _ = forward_and_stream(writer, ctx)

        assert status == 200
        assert total == len(body)
        # Check that response was sent with Content-Length (not chunked)
        first_sendall = client_sock.sendall.call_args_list[0]
        header_bytes = first_sendall[0][0]
        assert b"Content-Length:" in header_bytes
        assert b"Transfer-Encoding" not in header_bytes
        # Body sent as-is
        assert client_sock.sendall.call_args_list[1] == call(body)


class TestForwardAndStreamChunked:
    """Test forward_and_stream with chunked/no-Content-Length responses."""

    @patch("foreman.proxy.relay.http.client.HTTPSConnection")
    def test_rechunks_response_without_content_length(self, mock_conn_cls):
        client_sock = MagicMock()
        writer = RawSocketWriter(client_sock)
        chunk1 = b"hello "
        chunk2 = b"world"
        resp = _mock_response(
            headers=[("Content-Type", "application/x-git-upload-pack-result")],
            body_chunks=[chunk1, chunk2],
        )
        conn_instance = MagicMock()
        conn_instance.getresponse.return_value = resp
        mock_conn_cls.return_value = conn_instance

        ctx = _make_request_ctx(
            host="github.com", method="POST", path="/repo.git/git-upload-pack"
        )
        status, total, _ = forward_and_stream(writer, ctx)

        assert status == 200
        assert total == len(chunk1) + len(chunk2)

        calls = client_sock.sendall.call_args_list
        # First call: status line + headers with Transfer-Encoding: chunked
        header_bytes = calls[0][0][0]
        assert b"Transfer-Encoding: chunked" in header_bytes
        assert b"Content-Length" not in header_bytes

        # Subsequent calls: chunked-encoded data frames (size + data + CRLF)
        assert calls[1] == call(b"6\r\n")
        assert calls[2] == call(b"hello ")
        assert calls[3] == call(b"\r\n")
        assert calls[4] == call(b"5\r\n")
        assert calls[5] == call(b"world")
        assert calls[6] == call(b"\r\n")

        # Final call: chunked terminator
        assert calls[7] == call(b"0\r\n\r\n")

    @patch("foreman.proxy.relay.http.client.HTTPSConnection")
    def test_chunked_empty_body(self, mock_conn_cls):
        """Upstream returns no Content-Length and empty body (e.g. 204-like)."""
        client_sock = MagicMock()
        writer = RawSocketWriter(client_sock)
        resp = _mock_response(
            status=200,
            headers=[],
            body_chunks=[],
        )
        conn_instance = MagicMock()
        conn_instance.getresponse.return_value = resp
        mock_conn_cls.return_value = conn_instance

        ctx = _make_request_ctx(host="github.com", method="GET", path="/info/refs")
        status, total, _ = forward_and_stream(writer, ctx)

        assert status == 200
        assert total == 0
        calls = client_sock.sendall.call_args_list
        header_bytes = calls[0][0][0]
        assert b"Transfer-Encoding: chunked" in header_bytes
        # Only header + terminator, no data chunks
        assert calls[1] == call(b"0\r\n\r\n")

    @patch("foreman.proxy.relay.http.client.HTTPSConnection")
    def test_upstream_transfer_encoding_stripped(self, mock_conn_cls):
        """Upstream Transfer-Encoding header is not passed through to client."""
        client_sock = MagicMock()
        writer = RawSocketWriter(client_sock)
        resp = _mock_response(
            headers=[
                ("Transfer-Encoding", "chunked"),
                ("Content-Type", "text/plain"),
            ],
            body_chunks=[b"data"],
        )
        conn_instance = MagicMock()
        conn_instance.getresponse.return_value = resp
        mock_conn_cls.return_value = conn_instance

        ctx = _make_request_ctx(host="example.com", method="GET", path="/")
        forward_and_stream(writer, ctx)

        header_bytes = client_sock.sendall.call_args_list[0][0][0]
        # Should have our own Transfer-Encoding: chunked, NOT upstream's
        # (upstream's is stripped; ours is added)
        assert header_bytes.count(b"Transfer-Encoding") == 1
        assert b"Transfer-Encoding: chunked" in header_bytes


# ---------------------------------------------------------------------------
# Tests: read_http_request (header parsing and leftover handling)
# ---------------------------------------------------------------------------


class TestReadHttpRequest:
    """Test read_http_request returns leftover bytes correctly."""

    def _make_sock(self, chunks: list[bytes]) -> MagicMock:
        """Create a mock socket that returns the given chunks on recv()."""
        sock = MagicMock()
        it = iter(chunks)
        sock.recv = lambda _size: next(it, b"")
        return sock

    def test_basic_request(self):
        data = b"GET /path HTTP/1.1\r\nHost: example.com\r\n\r\n"
        sock = self._make_sock([data])
        req_line, headers, leftover = read_http_request(sock)
        assert req_line == "GET /path HTTP/1.1"
        assert ("Host", "example.com") in headers
        assert leftover == b""

    def test_leftover_bytes_returned(self):
        """Bytes after \\r\\n\\r\\n are returned as leftover, not discarded."""
        body = b"request body data"
        data = b"POST /upload HTTP/1.1\r\nContent-Length: 17\r\n\r\n" + body
        sock = self._make_sock([data])
        req_line, _headers, leftover = read_http_request(sock)
        assert req_line == "POST /upload HTTP/1.1"
        assert leftover == body

    def test_initial_buf_used(self):
        """Leftover from a previous call is consumed via initial_buf."""
        # Simulate: previous read over-read into the next request's headers
        initial = b"GET /second HTTP/1.1\r\nHost: ex"
        remaining = b"ample.com\r\n\r\n"
        sock = self._make_sock([remaining])
        req_line, headers, leftover = read_http_request(sock, initial_buf=initial)
        assert req_line == "GET /second HTTP/1.1"
        assert ("Host", "example.com") in headers
        assert leftover == b""

    def test_initial_buf_contains_full_request(self):
        """If initial_buf already has a complete request, no recv is needed."""
        data = b"GET / HTTP/1.1\r\nHost: h\r\n\r\n"
        sock = self._make_sock([])  # recv should not be called
        req_line, _headers, leftover = read_http_request(sock, initial_buf=data)
        assert req_line == "GET / HTTP/1.1"
        assert leftover == b""

    def test_connection_closed(self):
        sock = self._make_sock([b""])
        req_line, _headers, leftover = read_http_request(sock)
        assert req_line is None
        assert leftover == b""


# ---------------------------------------------------------------------------
# Tests: handle_plain_http_proxy
# ---------------------------------------------------------------------------


class TestHandlePlainHttpProxy:
    """Test the plain HTTP forward proxy handler."""

    def _make_handler(
        self,
        path: str = "http://deb.debian.org/debian/pool/main/",
        method: str = "GET",
        headers: dict | None = None,
        secret: str = "test-secret",
    ) -> MagicMock:
        """Create a mock HTTP handler for plain proxy requests."""
        handler = MagicMock()
        handler.path = path
        handler.command = method
        handler.wfile = MagicMock()

        hdrs = MagicMock()
        header_dict = headers or {}
        if secret:
            import base64

            creds = base64.b64encode(f"{secret}:x".encode()).decode()
            header_dict["Proxy-Authorization"] = f"Basic {creds}"
        hdrs.get = lambda k, default="": header_dict.get(k, default)
        hdrs.__iter__ = lambda s: iter(header_dict.keys())
        hdrs.__getitem__ = lambda s, k: header_dict[k]
        hdrs.items = lambda: header_dict.items()
        handler.headers = hdrs
        handler.rfile = MagicMock()
        handler.rfile.read = MagicMock(return_value=b"")

        # Wire up session_manager with a matching session
        session = _make_session(
            profile=ProfileConfig(
                template="test",
                internet=False,
                http_proxy=HttpProxyConfig(
                    rules=(HttpProxyRule(domain_glob="deb.debian.org"),)
                ),
            )
        )
        handler.session_manager = MagicMock()
        handler.session_manager.get_session = MagicMock(return_value=session)

        return handler

    def test_rejects_unauthenticated(self):
        """Missing Proxy-Authorization returns 407."""
        handler = self._make_handler(secret="")
        handle_plain_http_proxy(handler)
        handler.send_response.assert_called_once_with(407)

    def test_rejects_blocked_domain(self):
        """Domain not in allowlist returns 403."""
        handler = self._make_handler(path="http://evil.com/malware")
        handle_plain_http_proxy(handler)
        handler.send_response.assert_called_once_with(403)

    @patch("foreman.proxy.relay._get_upstream_proxy", return_value=None)
    @patch("foreman.proxy.relay.http.client.HTTPConnection")
    def test_forwards_allowed_request(self, mock_conn_cls, _mock_proxy):
        """Allowed domain+path is forwarded to upstream."""
        handler = self._make_handler()
        resp = _mock_response(
            status=200,
            headers=[("Content-Length", "5"), ("Content-Type", "text/plain")],
            body_chunks=[b"hello"],
        )
        conn_instance = MagicMock()
        conn_instance.getresponse.return_value = resp
        mock_conn_cls.return_value = conn_instance

        handle_plain_http_proxy(handler)

        # Should have connected to the resolved IP via plain HTTP
        mock_conn_cls.assert_called_once_with("93.184.216.34", 80, timeout=600)
        conn_instance.request.assert_called_once()

        # Response sent back to client
        handler.send_response.assert_called_once_with(200, "OK")

    @patch("foreman.proxy.relay._get_upstream_proxy", return_value=None)
    @patch("foreman.proxy.relay.http.client.HTTPConnection")
    def test_audit_logs_allowed(self, mock_conn_cls, _mock_proxy):
        """Allowed requests are audit-logged with allowed=True."""
        handler = self._make_handler()
        resp = _mock_response(
            status=200,
            headers=[("Content-Length", "5")],
            body_chunks=[b"hello"],
        )
        conn_instance = MagicMock()
        conn_instance.getresponse.return_value = resp
        mock_conn_cls.return_value = conn_instance

        handle_plain_http_proxy(handler)

        session = handler.session_manager.get_session.return_value
        session.audit_log.log.assert_called_with(
            "http_proxy_request",
            host="deb.debian.org",
            method="GET",
            path="/debian/pool/main/",
            allowed=True,
            response_bytes=5,
            use_tls=False,
        )

    def test_audit_logs_blocked(self):
        """Blocked requests are audit-logged with allowed=False."""
        handler = self._make_handler(path="http://evil.com/bad")
        handle_plain_http_proxy(handler)

        session = handler.session_manager.get_session.return_value
        session.audit_log.log.assert_called_with(
            "http_proxy_request",
            host="evil.com",
            method="GET",
            path="/bad",
            allowed=False,
        )

    @patch("foreman.proxy.relay._get_upstream_proxy", return_value=None)
    @patch("foreman.proxy.relay.http.client.HTTPConnection")
    def test_proxy_authorization_stripped_before_forward(
        self, mock_conn_cls, _mock_proxy
    ):
        """Proxy-Authorization must not leak to upstream."""
        header_dict = {
            "Proxy-Authorization": "Basic dGVzdC1zZWNyZXQ6eA==",
            "Proxy-Connection": "keep-alive",
            "Accept": "text/html",
        }
        handler = self._make_handler(headers=header_dict)
        resp = _mock_response(
            status=200,
            headers=[("Content-Length", "2")],
            body_chunks=[b"ok"],
        )
        conn_instance = MagicMock()
        conn_instance.getresponse.return_value = resp
        mock_conn_cls.return_value = conn_instance

        handle_plain_http_proxy(handler)

        call_kwargs = conn_instance.request.call_args
        sent_headers = call_kwargs.kwargs.get("headers") or call_kwargs[1].get(
            "headers", {}
        )
        assert "proxy-authorization" not in sent_headers
        assert "proxy-connection" not in sent_headers


# ---------------------------------------------------------------------------
# Tests: request header allowlisting (anti-exfiltration)
# ---------------------------------------------------------------------------


class TestHeaderHandling:
    """Verify forward_and_stream's header handling.

    forward_and_stream is a dumb pipe: it sends upstream_headers as-is,
    except it forces Host to the target domain and adds a default
    User-Agent if none is present.  Header filtering (allowlist) is the
    caller's responsibility.
    """

    @patch("foreman.proxy.relay.http.client.HTTPSConnection")
    def test_upstream_headers_passed_through(self, mock_conn_cls):
        """upstream_headers dict is sent to upstream as-is."""
        client_sock = MagicMock()
        writer = RawSocketWriter(client_sock)
        resp = _mock_response(
            headers=[("Content-Length", "2")],
            body_chunks=[b"ok"],
        )
        conn_instance = MagicMock()
        conn_instance.getresponse.return_value = resp
        mock_conn_cls.return_value = conn_instance

        ctx = _make_request_ctx(
            host="pypi.org",
            method="GET",
            path="/simple/",
            headers={
                "accept": "application/json",
                "content-type": "application/octet-stream",
                "authorization": "Bearer injected-key",
            },
        )
        forward_and_stream(writer, ctx)

        call_kwargs = conn_instance.request.call_args
        sent_headers = call_kwargs.kwargs.get("headers") or call_kwargs[1].get(
            "headers", {}
        )
        assert sent_headers["accept"] == "application/json"
        assert sent_headers["content-type"] == "application/octet-stream"
        assert sent_headers["authorization"] == "Bearer injected-key"

    @patch("foreman.proxy.relay.http.client.HTTPSConnection")
    def test_default_user_agent_added_when_missing(self, mock_conn_cls):
        """Default User-Agent is added when upstream_headers doesn't include one."""
        client_sock = MagicMock()
        writer = RawSocketWriter(client_sock)
        resp = _mock_response(
            headers=[("Content-Length", "2")],
            body_chunks=[b"ok"],
        )
        conn_instance = MagicMock()
        conn_instance.getresponse.return_value = resp
        mock_conn_cls.return_value = conn_instance

        ctx = _make_request_ctx(host="pypi.org", method="GET", path="/simple/")
        forward_and_stream(writer, ctx)

        call_kwargs = conn_instance.request.call_args
        sent_headers = call_kwargs.kwargs.get("headers") or call_kwargs[1].get(
            "headers", {}
        )
        assert sent_headers.get("user-agent") == "python-requests/2.31.0"

    @patch("foreman.proxy.relay.http.client.HTTPSConnection")
    def test_custom_user_agent_preserved(self, mock_conn_cls):
        """When upstream_headers includes user-agent, it is not overwritten."""
        client_sock = MagicMock()
        writer = RawSocketWriter(client_sock)
        resp = _mock_response(
            headers=[("Content-Length", "2")],
            body_chunks=[b"ok"],
        )
        conn_instance = MagicMock()
        conn_instance.getresponse.return_value = resp
        mock_conn_cls.return_value = conn_instance

        ctx = _make_request_ctx(
            host="api.example.com",
            method="GET",
            path="/data",
            headers={"user-agent": "Nix/2.18"},
        )
        forward_and_stream(writer, ctx)

        call_kwargs = conn_instance.request.call_args
        sent_headers = call_kwargs.kwargs.get("headers") or call_kwargs[1].get(
            "headers", {}
        )
        assert sent_headers.get("user-agent") == "Nix/2.18"

    @patch("foreman.proxy.relay.http.client.HTTPSConnection")
    def test_host_always_forced_to_target(self, mock_conn_cls):
        """Host header is always set to the target domain."""
        client_sock = MagicMock()
        writer = RawSocketWriter(client_sock)
        resp = _mock_response(
            headers=[("Content-Length", "2")],
            body_chunks=[b"ok"],
        )
        conn_instance = MagicMock()
        conn_instance.getresponse.return_value = resp
        mock_conn_cls.return_value = conn_instance

        ctx = _make_request_ctx(
            host="pypi.org",
            method="GET",
            path="/simple/",
            headers={"host": "evil-smuggled-host.com"},
        )
        forward_and_stream(writer, ctx)

        call_kwargs = conn_instance.request.call_args
        sent_headers = call_kwargs.kwargs.get("headers") or call_kwargs[1].get(
            "headers", {}
        )
        assert sent_headers["host"] == "pypi.org"

    @patch("foreman.proxy.relay.http.client.HTTPSConnection")
    def test_client_host_header_overwritten(self, mock_conn_cls):
        """Client-supplied host header is overwritten with the target domain."""
        client_sock = MagicMock()
        writer = RawSocketWriter(client_sock)
        resp = _mock_response(
            headers=[("Content-Length", "2")],
            body_chunks=[b"ok"],
        )
        conn_instance = MagicMock()
        conn_instance.getresponse.return_value = resp
        mock_conn_cls.return_value = conn_instance

        ctx = _make_request_ctx(
            host="api.example.com",
            method="GET",
            path="/data",
            headers={"host": "evil.com"},
        )
        forward_and_stream(writer, ctx)

        call_kwargs = conn_instance.request.call_args
        sent_headers = call_kwargs.kwargs.get("headers") or call_kwargs[1].get(
            "headers", {}
        )
        assert sent_headers["host"] == "api.example.com"

    def test_host_in_extra_headers_rejected_at_rule_level(self):
        """HttpProxyRule rejects 'host' in extra_headers at definition time."""
        with pytest.raises(ValueError, match=r"host.*must not appear"):
            HttpProxyRule(
                domain_glob="example.com",
                extra_headers=["host"],
            )

    def test_allowlist_constant_is_lowercase(self):
        """All entries in ALLOWED_REQUEST_HEADERS are lowercase."""
        for header in ALLOWED_REQUEST_HEADERS:
            assert header == header.lower(), f"{header!r} is not lowercase"


# ---------------------------------------------------------------------------
# Tests: docker ruleset path patterns
# ---------------------------------------------------------------------------

# A valid sha256 digest (64 hex chars) for use in test paths.
_SHA = "a" * 64


class TestDockerRuleset:
    """Validate the docker ruleset allows the domains needed for
    pulling container images from Docker Hub (anonymous only)."""

    def _make_config(self):
        return HttpProxyConfig(rulesets=["docker"])

    # -- registry-1.docker.io --

    def test_registry_v2_allowed(self):
        config = self._make_config()
        assert match_rule(config, "registry-1.docker.io", "GET", "/v2/") is not None

    def test_registry_manifest_allowed(self):
        config = self._make_config()
        assert (
            match_rule(
                config,
                "registry-1.docker.io",
                "GET",
                "/v2/library/nginx/manifests/latest",
            )
            is not None
        )

    def test_registry_blob_allowed(self):
        config = self._make_config()
        assert (
            match_rule(
                config,
                "registry-1.docker.io",
                "GET",
                f"/v2/library/nginx/blobs/sha256:{_SHA}",
            )
            is not None
        )

    def test_registry_forwards_authorization(self):
        """Authorization header is forwarded for anonymous Bearer tokens."""
        config = self._make_config()
        rule = match_rule(config, "registry-1.docker.io", "GET", "/v2/")
        assert rule is not None
        assert "authorization" in rule.extra_headers

    def test_registry_rejects_post(self):
        """Image push (POST) must not be allowed (default methods: GET/HEAD)."""
        config = self._make_config()
        assert (
            match_rule(
                config,
                "registry-1.docker.io",
                "POST",
                "/v2/library/nginx/blobs/uploads/",
            )
            is None
        )

    # -- auth.docker.io --

    def test_auth_token_allowed(self):
        config = self._make_config()
        assert (
            match_rule(
                config,
                "auth.docker.io",
                "GET",
                "/token?service=registry.docker.io&scope=repository:library/nginx:pull",
            )
            is not None
        )

    def test_auth_does_not_forward_authorization(self):
        """auth.docker.io does not forward authorization headers."""
        config = self._make_config()
        rule = match_rule(config, "auth.docker.io", "GET", "/token")
        assert rule is not None
        assert "authorization" not in rule.extra_headers

    # -- CDN domains --

    def test_cdn_cloudflare_allowed(self):
        config = self._make_config()
        assert (
            match_rule(
                config,
                "production.cloudflare.docker.com",
                "GET",
                f"/registry-v2/docker/registry/v2/blobs/sha256/aa/{_SHA}/data",
            )
            is not None
        )

    def test_cdn_r2_allowed(self):
        config = self._make_config()
        assert (
            match_rule(
                config,
                "docker-images-prod.abcdef1234567890abcdef1234567890.r2.cloudflarestorage.com",
                "GET",
                f"/registry-v2/docker/registry/v2/blobs/sha256/aa/{_SHA}/data",
            )
            is not None
        )

    # -- unrelated domains --

    def test_unrelated_domain_blocked(self):
        config = self._make_config()
        assert match_rule(config, "evil.com", "GET", "/anything") is None

    def test_other_registry_blocked(self):
        """Only Docker Hub, not other registries."""
        config = self._make_config()
        assert (
            match_rule(config, "gcr.io", "GET", "/v2/library/nginx/manifests/latest")
            is None
        )


# ---------------------------------------------------------------------------
# Tests: incus ruleset path patterns
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Tests: domain glob matching
# ---------------------------------------------------------------------------


class TestDomainGlobMatching:
    """Validate glob-style wildcards in HttpProxyRule.domain_glob."""

    def test_star_matches_subdomain(self):
        config = HttpProxyConfig(
            rules=(HttpProxyRule(domain_glob="*.example.com", methods=["GET"]),)
        )
        assert match_rule(config, "sub.example.com", "GET", "/") is not None

    def test_star_does_not_match_deep_subdomain(self):
        """'*' does not match dots, so it cannot cross subdomain boundaries."""
        config = HttpProxyConfig(
            rules=(HttpProxyRule(domain_glob="*.example.com", methods=["GET"]),)
        )
        assert match_rule(config, "a.b.c.example.com", "GET", "/") is None

    def test_star_matches_empty_prefix(self):
        """'*' can match zero characters — .example.com matches *.example.com."""
        config = HttpProxyConfig(
            rules=(HttpProxyRule(domain_glob="*.example.com", methods=["GET"]),)
        )
        assert match_rule(config, ".example.com", "GET", "/") is not None

    def test_star_rejects_unrelated_domain(self):
        config = HttpProxyConfig(
            rules=(HttpProxyRule(domain_glob="*.example.com", methods=["GET"]),)
        )
        assert match_rule(config, "evil.com", "GET", "/") is None

    def test_question_mark_matches_single_char(self):
        config = HttpProxyConfig(
            rules=(HttpProxyRule(domain_glob="cdn?.cdn.net", methods=["GET"]),)
        )
        assert match_rule(config, "cdn1.cdn.net", "GET", "/") is not None
        assert match_rule(config, "cdna.cdn.net", "GET", "/") is not None

    def test_question_mark_rejects_multi_char(self):
        config = HttpProxyConfig(
            rules=(HttpProxyRule(domain_glob="cdn?.cdn.net", methods=["GET"]),)
        )
        assert match_rule(config, "cdn12.cdn.net", "GET", "/") is None

    def test_question_mark_rejects_empty(self):
        config = HttpProxyConfig(
            rules=(HttpProxyRule(domain_glob="cdn?.cdn.net", methods=["GET"]),)
        )
        assert match_rule(config, "cdn.cdn.net", "GET", "/") is None

    def test_literal_domain_still_works(self):
        """Domains without wildcards should match literally."""
        config = HttpProxyConfig(
            rules=(HttpProxyRule(domain_glob="exact.example.com", methods=["GET"]),)
        )
        assert match_rule(config, "exact.example.com", "GET", "/") is not None
        assert match_rule(config, "other.example.com", "GET", "/") is None

    def test_star_does_not_match_unsafe_chars(self):
        """Wildcards only match label characters [a-z0-9-]."""
        config = HttpProxyConfig(
            rules=(HttpProxyRule(domain_glob="*.example.com", methods=["GET"]),)
        )
        assert match_rule(config, "sub/../../.example.com", "GET", "/") is None

    def test_dots_in_pattern_are_literal(self):
        """Dots in the domain pattern are literal, not regex wildcards."""
        config = HttpProxyConfig(
            rules=(HttpProxyRule(domain_glob="*.example.com", methods=["GET"]),)
        )
        assert match_rule(config, "subXexampleXcom", "GET", "/") is None

    # ---------------------------------------------------------------------------
    # Tests: HttpProxyRule capability field
    # ---------------------------------------------------------------------------

    @patch("foreman.proxy.relay.http.client.HTTPSConnection")
    def test_forward_and_stream_returns_status_and_bytes(self, mock_conn_cls):
        """forward_and_stream returns (status_code, response_bytes)."""
        client_sock = MagicMock()
        writer = RawSocketWriter(client_sock)
        body = b"hello"
        resp = _mock_response(
            status=201,
            headers=[("Content-Length", str(len(body)))],
            body_chunks=[body],
        )
        conn_instance = MagicMock()
        conn_instance.getresponse.return_value = resp
        mock_conn_cls.return_value = conn_instance

        ctx = _make_request_ctx(
            host="api.example.com", method="POST", path="/create", body=b"{}"
        )
        status, total, _ = forward_and_stream(writer, ctx)
        assert status == 201
        assert total == len(body)


# ---------------------------------------------------------------------------
# Tests: RequestContext dataclass
# ---------------------------------------------------------------------------


class TestRequestContext:
    """Validate the RequestContext dataclass."""

    def test_request_context_creation(self):
        """RequestContext can be created with all required fields."""
        ctx = RequestContext(
            session=MagicMock(),
            method="POST",
            path="/api/documents.search",
            headers={"content-type": "application/json"},
            body=b'{"query": "test"}',
            host="outline.example.com",
            port=443,
        )
        assert ctx.method == "POST"
        assert ctx.path == "/api/documents.search"
        assert ctx.host == "outline.example.com"
        assert ctx.port == 443
        assert ctx.body == b'{"query": "test"}'

    def test_request_context_headers_mutable(self):
        """RequestContext headers dict is mutable."""
        ctx = RequestContext(
            session=MagicMock(),
            method="GET",
            path="/",
            headers={"accept": "text/html"},
            body=b"",
            host="example.com",
            port=443,
        )
        ctx.headers["authorization"] = "Bearer token"
        assert ctx.headers["authorization"] == "Bearer token"
        assert len(ctx.headers) == 2


# ---------------------------------------------------------------------------
# Tests: Capability base class proxy handler methods
# ---------------------------------------------------------------------------


class TestCapabilityProxyHandlerDefaults:
    """Validate the default behaviour of Capability proxy handler methods."""

    def test_forward_request_default_is_noop(self):
        """Default forward_request does nothing."""
        from foreman.capabilities import Capability

        cap = Capability()
        ctx = RequestContext(
            session=MagicMock(),
            method="GET",
            path="/",
            headers={"accept": "text/html"},
            body=b"",
            host="example.com",
            port=443,
        )
        original_headers = dict(ctx.headers)
        cap.forward_request(ctx)
        # Headers should be unchanged
        assert ctx.headers == original_headers

    def test_relay_response_default_is_noop(self):
        """Default relay_response does nothing."""
        from foreman.capabilities import Capability

        cap = Capability()
        ctx = RequestContext(
            session=MagicMock(),
            method="GET",
            path="/",
            headers={},
            body=b"",
            host="example.com",
            port=443,
        )
        # Should not raise
        cap.relay_response(ctx, 200, None, 42)

    def test_forward_request_defaults_to_no_buffering(self):
        """Default forward_request returns False (no response buffering)."""
        from foreman.capabilities import Capability

        cap = Capability()
        ctx = RequestContext(
            session=MagicMock(),
            method="GET",
            path="/",
            headers={},
            body=b"",
            host="example.com",
            port=443,
        )
        assert cap.forward_request(ctx) is False


# ---------------------------------------------------------------------------
# Tests: resolve_host (DNS resolution)
# ---------------------------------------------------------------------------


class TestResolveHost:
    """Tests for resolve_host() — hostname-to-IP resolution."""

    def test_ipv4_literal_returned_directly(self):
        assert resolve_host("8.8.8.8") == {"8.8.8.8"}

    def test_ipv4_private_literal_returned_directly(self):
        assert resolve_host("127.0.0.1") == {"127.0.0.1"}

    def test_ipv6_literal_returned_directly(self):
        assert resolve_host("::1") == {"::1"}

    def test_bracket_wrapped_ipv6_strips_brackets(self):
        assert resolve_host("[::1]") == {"::1"}
        assert resolve_host("[fe80::1]") == {"fe80::1"}

    @patch("foreman.proxy.allowlist.socket.getaddrinfo")
    def test_domain_resolved_via_dns(self, mock_getaddrinfo):
        mock_getaddrinfo.return_value = [
            (2, 1, 6, "", ("93.184.216.34", 0)),
        ]
        assert resolve_host("example.com") == {"93.184.216.34"}
        mock_getaddrinfo.assert_called_once()

    @patch("foreman.proxy.allowlist.socket.getaddrinfo")
    def test_dns_failure_raises(self, mock_getaddrinfo):
        import socket

        mock_getaddrinfo.side_effect = socket.gaierror("fail")
        with pytest.raises(HostResolutionError, match="could not be resolved"):
            resolve_host("nonexistent.example.com")

    @patch("foreman.proxy.allowlist.socket.getaddrinfo")
    def test_returns_all_addresses(self, mock_getaddrinfo):
        mock_getaddrinfo.return_value = [
            (2, 1, 6, "", ("1.2.3.4", 0)),
            (10, 1, 6, "", ("::1", 0, 0, 0)),
            (2, 1, 6, "", ("5.6.7.8", 0)),
        ]
        assert resolve_host("multi.example.com") == {"1.2.3.4", "::1", "5.6.7.8"}

    @patch("foreman.proxy.allowlist.socket.getaddrinfo")
    def test_deduplicates_addresses(self, mock_getaddrinfo):
        mock_getaddrinfo.return_value = [
            (2, 1, 6, "", ("1.2.3.4", 0)),
            (2, 1, 6, "", ("1.2.3.4", 0)),
            (2, 1, 6, "", ("5.6.7.8", 0)),
        ]
        assert resolve_host("dup.example.com") == {"1.2.3.4", "5.6.7.8"}


# ---------------------------------------------------------------------------
# Tests: is_private_ip (private/internal IP blocking)
# ---------------------------------------------------------------------------


class TestIsPrivateIP:
    """Tests for is_private_ip() — detect non-globally-routable IPs."""

    def test_ipv4_loopback(self):
        assert is_private_ip("127.0.0.1")
        assert is_private_ip("127.255.255.255")

    def test_ipv4_rfc1918(self):
        assert is_private_ip("10.0.0.1")
        assert is_private_ip("10.255.255.255")
        assert is_private_ip("172.16.0.1")
        assert is_private_ip("172.31.255.255")
        assert is_private_ip("192.168.0.1")
        assert is_private_ip("192.168.255.255")

    def test_ipv4_link_local(self):
        assert is_private_ip("169.254.0.1")
        assert is_private_ip("169.254.169.254")

    def test_ipv4_zero(self):
        assert is_private_ip("0.0.0.0")

    def test_ipv6_loopback(self):
        assert is_private_ip("::1")

    def test_ipv6_link_local(self):
        assert is_private_ip("fe80::1")

    def test_ipv6_ula(self):
        assert is_private_ip("fd00::1")

    def test_multicast(self):
        assert is_private_ip("224.0.0.1")
        assert is_private_ip("239.255.255.250")

    def test_ipv4_mapped_ipv6(self):
        assert is_private_ip("::ffff:127.0.0.1")
        assert is_private_ip("::ffff:10.0.0.1")

    def test_public_ipv4(self):
        assert not is_private_ip("8.8.8.8")
        assert not is_private_ip("93.184.216.34")

    def test_public_ipv6(self):
        assert not is_private_ip("2001:4860:4860::8888")


# ---------------------------------------------------------------------------
# Tests: filter_and_forward blocks private IPs for internet=True
# ---------------------------------------------------------------------------


class TestFilterAndForwardPrivateIPBlocking:
    """Verify that filter_and_forward blocks private IPs."""

    @patch("foreman.proxy.relay.is_private_ip")
    @patch("foreman.proxy.relay.resolve_host")
    @patch("foreman.proxy.relay.forward_and_stream")
    def test_internet_true_blocks_private_ip(
        self, mock_fwd, mock_resolve, mock_is_private
    ):
        """internet=True with no rule match blocks private IPs."""
        mock_resolve.return_value = {"127.0.0.1"}
        mock_is_private.return_value = True

        from foreman.proxy.relay import HandlerWriter, filter_and_forward

        session = _make_session(profile=ProfileConfig(template="test", internet=True))
        ctx = RequestContext(
            session=session,
            method="GET",
            path="/",
            headers={},
            body=b"",
            host="127.0.0.1",
            port=80,
        )
        writer = MagicMock(spec=HandlerWriter)
        status, nbytes, _body = filter_and_forward(writer, ctx, use_tls=False)

        assert status == 0
        assert nbytes == -1
        writer.send_error.assert_called_once()
        assert "private" in writer.send_error.call_args[0][1].lower()
        mock_fwd.assert_not_called()
        session.audit_log.log.assert_called()

    @patch("foreman.proxy.relay.resolve_host")
    @patch("foreman.proxy.relay.forward_and_stream")
    def test_internet_true_allows_public_ip(self, mock_fwd, mock_resolve):
        """internet=True with no rule match allows public IPs."""
        mock_resolve.return_value = {"93.184.216.34"}
        mock_fwd.return_value = (200, 100, None)

        from foreman.proxy.relay import HandlerWriter, filter_and_forward

        session = _make_session(profile=ProfileConfig(template="test", internet=True))
        ctx = RequestContext(
            session=session,
            method="GET",
            path="/",
            headers={},
            body=b"",
            host="example.com",
            port=443,
        )
        writer = MagicMock(spec=HandlerWriter)
        status, _nbytes, _body = filter_and_forward(writer, ctx, use_tls=True)

        assert status == 200
        assert ctx.resolved_addrs == {"93.184.216.34"}
        mock_fwd.assert_called_once()

    @patch("foreman.proxy.relay.resolve_host")
    @patch("foreman.proxy.relay.forward_and_stream")
    def test_dns_failure_blocks_unmatched(self, mock_fwd, mock_resolve):
        """DNS failure blocks unmatched internet=True requests."""
        mock_resolve.side_effect = HostResolutionError(
            "evil.example.com could not be resolved"
        )

        from foreman.proxy.relay import HandlerWriter, filter_and_forward

        session = _make_session(profile=ProfileConfig(template="test", internet=True))
        ctx = RequestContext(
            session=session,
            method="GET",
            path="/",
            headers={},
            body=b"",
            host="evil.example.com",
            port=443,
        )
        writer = MagicMock(spec=HandlerWriter)
        status, nbytes, _body = filter_and_forward(writer, ctx, use_tls=True)

        assert status == 0
        assert nbytes == -1
        mock_fwd.assert_not_called()

    @patch("foreman.proxy.relay.is_private_ip")
    @patch("foreman.proxy.relay.forward_and_stream")
    def test_matched_rule_skips_private_ip_check(self, mock_fwd, mock_is_private):
        """A ruleset rule match skips the private IP check."""
        mock_fwd.return_value = (200, 50, None)

        from foreman.proxy.relay import HandlerWriter, filter_and_forward

        session = _make_session(
            profile=ProfileConfig(
                template="test",
                internet=True,
                http_proxy=HttpProxyConfig(
                    rules=(HttpProxyRule(domain_glob="10.0.0.5"),)
                ),
            )
        )
        ctx = RequestContext(
            session=session,
            method="GET",
            path="/api",
            headers={},
            body=b"",
            host="10.0.0.5",
            port=80,
        )
        writer = MagicMock(spec=HandlerWriter)
        status, _nbytes, _body = filter_and_forward(writer, ctx, use_tls=False)

        assert status == 200
        mock_is_private.assert_not_called()

    @patch("foreman.proxy.relay.is_private_ip")
    @patch("foreman.proxy.relay.forward_and_stream")
    def test_capability_match_skips_private_ip_check(self, mock_fwd, mock_is_private):
        """A capability match skips the private IP check."""
        mock_fwd.return_value = (200, 50, None)

        from foreman.proxy.relay import HandlerWriter, filter_and_forward

        session = _make_session(profile=ProfileConfig(template="test", internet=True))
        cap = MagicMock()
        cap.matches.return_value = True
        cap.forward_request.return_value = False
        cap.relay_response.return_value = None
        session.capabilities = [cap]

        ctx = RequestContext(
            session=session,
            method="GET",
            path="/",
            headers={},
            body=b"",
            host="10.0.0.1",
            port=443,
        )
        writer = MagicMock(spec=HandlerWriter)
        status, _nbytes, _body = filter_and_forward(writer, ctx, use_tls=True)

        assert status == 200
        mock_is_private.assert_not_called()

    @patch("foreman.proxy.relay.is_private_ip")
    @patch("foreman.proxy.relay.resolve_host")
    def test_internet_false_blocks_before_private_check(
        self, mock_resolve, mock_is_private
    ):
        """internet=False blocks at the allowlist level first."""
        from foreman.proxy.relay import HandlerWriter, filter_and_forward

        session = _make_session(profile=ProfileConfig(template="test", internet=False))
        ctx = RequestContext(
            session=session,
            method="GET",
            path="/",
            headers={},
            body=b"",
            host="evil.com",
            port=443,
        )
        writer = MagicMock(spec=HandlerWriter)
        status, nbytes, _body = filter_and_forward(writer, ctx, use_tls=True)

        assert status == 0
        assert nbytes == -1
        mock_resolve.assert_not_called()
        mock_is_private.assert_not_called()


# ---------------------------------------------------------------------------
# Tests: _PinnedSSLContext and always-resolve behavior
# ---------------------------------------------------------------------------


class TestPinnedSSLContext:
    """Verify that _PinnedSSLContext forces the correct server_hostname."""

    def test_forces_server_hostname(self):
        """wrap_socket receives the pinned hostname, not the resolved IP."""
        from foreman.proxy.relay import _PinnedSSLContext

        context = _PinnedSSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_default_certs()
        context._pinned_server_hostname = "example.com"

        with patch.object(
            ssl.SSLContext, "wrap_socket", return_value=MagicMock()
        ) as mock_wrap:
            sock = MagicMock()
            context.wrap_socket(sock, server_hostname="93.184.216.34")
            mock_wrap.assert_called_once()
            assert mock_wrap.call_args[1]["server_hostname"] == "example.com"

    def test_https_connection_uses_pinned_context(self):
        """HTTPSConnection created with resolved IP + pinned context."""
        from foreman.proxy.relay import _PinnedSSLContext

        context = _PinnedSSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_default_certs()
        context._pinned_server_hostname = "example.com"

        conn = http.client.HTTPSConnection("93.184.216.34", 443, context=context)
        assert conn.host == "93.184.216.34"
        assert conn._context._pinned_server_hostname == "example.com"
