"""MITM relay and HTTP forwarding/streaming logic.

Handles reading HTTP requests from decrypted TLS sockets, forwarding to
upstream servers, and streaming responses back.  Shared between the CONNECT
(TLS MITM) and plain-HTTP proxy paths.
"""

from __future__ import annotations

import base64
import contextlib
import http.client
import logging
import os
import ssl
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from foreman.capabilities import RequestContext
from foreman.proxy.allowlist import (
    HostResolutionError,
    is_private_ip,
    match_rule,
    resolve_host,
    validate_tunnel_request,
)
from foreman.proxy.proxy_utils import (
    STREAM_CHUNK_SIZE,
    TIMEOUT,
    parse_content_length,
    stream_response_body,
)

if TYPE_CHECKING:
    from foreman.session import Session

logger = logging.getLogger(__name__)

# Size limits to prevent memory exhaustion / DoS.
MAX_REQUEST_BODY = 10 * 1024 * 1024  # 10 MB — uploads through proxy are rare
MAX_HEADER_BLOCK = 64 * 1024  # 64 KB — more than enough for any sane headers

# ---------------------------------------------------------------------------
# Request header allowlist — anti-exfiltration measure
# ---------------------------------------------------------------------------
# Only these headers are forwarded to upstream servers.  Everything else
# (Authorization, Cookie, X-* custom headers, etc.) is silently stripped
# to prevent data exfiltration via request headers.
#
# Example attack: an agent authenticates to GitHub with a browser cookie or
# PAT (via Authorization/Cookie headers) to clone/download from a private
# org.  The request gets logged in the org's audit log with the User-Agent,
# which the agent can use to exfiltrate data.  Stripping auth headers and
# overwriting User-Agent closes this class of side channels.
ALLOWED_REQUEST_HEADERS: frozenset[str] = frozenset(
    {
        "accept",
        "accept-encoding",
        "accept-language",
        "cache-control",
        "content-encoding",
        "content-length",
        "content-type",
        "if-modified-since",
        "if-none-match",
        "range",
    }
)
# NOTE: Host is NOT in the allowlist — it is always forced to the
# target domain by forward_and_stream() and must never come from the
# client.
#
# User-Agent is also not in the default allowlist (anti-exfiltration).
# Ruleset rules can include "user-agent" in their extra_headers to
# forward the client's value.  Otherwise forward_and_stream() sends
# DEFAULT_USER_AGENT so that upstream servers that require one (e.g.
# GitHub) don't reject us.
DEFAULT_USER_AGENT = "python-requests/2.31.0"


# ---------------------------------------------------------------------------
# Client writer abstraction
# ---------------------------------------------------------------------------


class _ClientWriter:
    """Abstraction over how HTTP responses are written back to the client.

    Two concrete flavours:

    * **raw socket** — used by the MITM path where we own a bare
      ``ssl.SSLSocket`` and must write status/headers/body as raw bytes.
    * **handler** — used by the plain-HTTP path where we have a
      ``BaseHTTPRequestHandler`` with ``send_response``/``send_header``
      /``end_headers``/``wfile`` helpers.

    This lets ``forward_and_stream`` share all upstream-fetch and
    response-streaming logic between the two code paths.
    """

    def send_status_and_headers(
        self,
        status: int,
        reason: str,
        headers: list[tuple[str, str]],
        chunked: bool,
    ) -> None:
        raise NotImplementedError

    def write_body(self, data: bytes) -> None:
        raise NotImplementedError

    def flush(self) -> None:
        pass

    def send_error(self, status: int, message: str) -> None:
        raise NotImplementedError


class RawSocketWriter(_ClientWriter):
    """Write HTTP responses as raw bytes to an ssl.SSLSocket (MITM path)."""

    def __init__(self, sock: ssl.SSLSocket) -> None:
        self._sock = sock

    def send_status_and_headers(
        self,
        status: int,
        reason: str,
        headers: list[tuple[str, str]],
        chunked: bool,
    ) -> None:
        status_line = f"HTTP/1.1 {status} {reason}\r\n"
        header_str = ""
        for k, v in headers:
            header_str += f"{k}: {v}\r\n"
        if chunked:
            header_str += "Transfer-Encoding: chunked\r\n"
        header_str += "\r\n"
        self._sock.sendall((status_line + header_str).encode("iso-8859-1"))

    def write_body(self, data: bytes) -> None:
        self._sock.sendall(data)

    def send_error(self, status: int, message: str) -> None:
        send_mitm_error(self._sock, status, message)


class HandlerWriter(_ClientWriter):
    """Write HTTP responses via BaseHTTPRequestHandler (plain HTTP path)."""

    def __init__(self, handler: Any) -> None:
        self._handler = handler

    def send_status_and_headers(
        self,
        status: int,
        reason: str,
        headers: list[tuple[str, str]],
        chunked: bool,
    ) -> None:
        self._handler.send_response(status, reason)
        for k, v in headers:
            self._handler.send_header(k, v)
        if chunked:
            self._handler.send_header("Transfer-Encoding", "chunked")
        self._handler.end_headers()

    def write_body(self, data: bytes) -> None:
        self._handler.wfile.write(data)

    def flush(self) -> None:
        self._handler.wfile.flush()

    def send_error(self, status: int, message: str) -> None:
        from foreman.proxy.handlers import proxy_error

        proxy_error(self._handler, status, message)


# ---------------------------------------------------------------------------
# HTTP request reading
# ---------------------------------------------------------------------------


def read_http_request(
    sock: ssl.SSLSocket,
    initial_buf: bytes = b"",
) -> tuple[str | None, list[tuple[str, str]], bytes]:
    """Read an HTTP request line + headers from a socket.

    Returns (request_line, [(header_name, header_value), ...], leftover)
    or (None, [], b"") if the connection was closed.

    *initial_buf* is prepended to the read buffer (leftover bytes from a
    previous read).  *leftover* in the return value contains any bytes
    read past the ``\\r\\n\\r\\n`` header terminator — these belong to the
    request body and must not be discarded.

    Enforces a maximum header block size to prevent memory exhaustion.
    """
    buf = bytearray(initial_buf)
    while b"\r\n\r\n" not in buf:
        if len(buf) > MAX_HEADER_BLOCK:
            logger.warning("Header block exceeds %d bytes, dropping", MAX_HEADER_BLOCK)
            return None, [], b""
        try:
            chunk = sock.recv(4096)
        except (ConnectionError, ssl.SSLError, OSError):
            return None, [], b""
        if not chunk:
            return None, [], b""
        buf.extend(chunk)

    header_block, leftover = bytes(buf).split(b"\r\n\r\n", 1)
    lines = header_block.decode("iso-8859-1").split("\r\n")
    if not lines:
        return None, [], b""

    request_line = lines[0]
    headers: list[tuple[str, str]] = []
    for line in lines[1:]:
        if ":" in line:
            name, _, value = line.partition(":")
            headers.append((name.strip(), value.strip()))

    return request_line, headers, leftover


def recv_exact(sock: ssl.SSLSocket, n: int) -> bytes:
    """Receive exactly *n* bytes from the socket."""
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(min(n - len(buf), 65536))
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


# ---------------------------------------------------------------------------
# Upstream proxy support (for foreman-in-foreman)
# ---------------------------------------------------------------------------


def _get_upstream_proxy(
    host: str, use_tls: bool
) -> tuple[str, int, dict[str, str]] | None:
    """Check if outgoing connections should go through an HTTP proxy.

    Reads ``HTTPS_PROXY`` / ``HTTP_PROXY`` from the environment and respects
    ``NO_PROXY``.  Returns ``(proxy_host, proxy_port, proxy_headers)`` or
    ``None`` if no proxy is configured or the target is excluded.

    This enables foreman-in-foreman: the inner foreman's relay sends
    upstream requests through the outer foreman's proxy, which performs
    its own MITM credential injection.
    """
    # Check NO_PROXY first.
    no_proxy = os.environ.get("NO_PROXY", os.environ.get("no_proxy", ""))
    for entry in no_proxy.split(","):
        entry = entry.strip()
        if not entry:
            continue
        if host == entry or host.endswith("." + entry):
            return None

    proxy_url = None
    if use_tls:
        proxy_url = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    if not proxy_url:
        proxy_url = os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy")
    if not proxy_url:
        return None

    parsed = urlparse(proxy_url)
    proxy_host = parsed.hostname
    if not proxy_host:
        return None
    proxy_port = parsed.port or (443 if parsed.scheme == "https" else 80)

    headers: dict[str, str] = {}
    if parsed.username:
        creds = f"{parsed.username}:{parsed.password or ''}"
        headers["Proxy-Authorization"] = (
            f"Basic {base64.b64encode(creds.encode()).decode()}"
        )

    return proxy_host, proxy_port, headers


# ---------------------------------------------------------------------------
# Forwarding and streaming
# ---------------------------------------------------------------------------



class _PinnedSSLContext(ssl.SSLContext):
    """SSLContext that forces ``server_hostname`` for SNI and cert verification.

    Used when connecting to a pre-resolved IP: the TCP socket targets
    the IP address, but TLS must negotiate with the original hostname
    for SNI and certificate validation.
    """

    _pinned_server_hostname: str

    def wrap_socket(self, *args: Any, **kwargs: Any) -> ssl.SSLSocket:
        kwargs["server_hostname"] = self._pinned_server_hostname
        return super().wrap_socket(*args, **kwargs)


def _connect_resolved(
    addrs: set[str],
    host: str,
    port: int,
    use_tls: bool,
) -> http.client.HTTPConnection:
    """Try connecting to each resolved address in order.

    Mirrors ``socket.create_connection`` behaviour: tries each address
    and raises the last error if none succeed.  For HTTPS, the original
    *host* is used for SNI and cert verification via ``_PinnedSSLContext``.
    """
    tls_context: _PinnedSSLContext | None = None
    if use_tls:
        tls_context = _PinnedSSLContext(ssl.PROTOCOL_TLS_CLIENT)
        tls_context.load_default_certs()
        # ssl.create_default_context() sets these, but we build
        # the context by hand (to subclass it), so replicate them.
        tls_context.verify_flags |= (
            ssl.VERIFY_X509_PARTIAL_CHAIN | ssl.VERIFY_X509_STRICT
        )
        tls_context._pinned_server_hostname = host

    last_exc: Exception | None = None
    for addr in addrs:
        if tls_context is None:
            conn = http.client.HTTPConnection(addr, port, timeout=TIMEOUT)
        else:
            conn = http.client.HTTPSConnection(
                addr, port, timeout=TIMEOUT, context=tls_context
            )
        try:
            conn.connect()
            return conn
        except (ConnectionError, OSError) as exc:
            last_exc = exc
            conn.close()
    raise last_exc  # type: ignore[misc]


def forward_and_stream(
    writer: _ClientWriter,
    ctx: RequestContext,
    *,
    use_tls: bool = True,
    buffer_response: bool = False,
) -> tuple[int, int, bytes | None]:
    """Forward a request to upstream and stream the response back to the client.

    *ctx* carries the full upstream request: host, port, method, path,
    headers, and body.  Callers build the ``RequestContext`` with the
    appropriate header filtering / credential injection already applied.
    This function only forces ``Host`` to ``ctx.host`` and adds a default
    ``User-Agent`` if none is present.

    Returns ``(http_status, response_bytes, response_body)`` — the HTTP
    status code from upstream, the number of response body bytes streamed,
    and the response body (only when *buffer_response* is True; None
    otherwise).  On error (after sending an error response to the client),
    returns ``(0, -1, None)``.

    The response is streamed in chunks to avoid buffering large downloads
    (e.g. pip packages) entirely in memory.  When *buffer_response* is True,
    the entire response is also captured in memory and returned — use this
    for capability response parsing (e.g. LLM token counting).

    *writer* abstracts over the client connection (raw TLS socket vs
    ``BaseHTTPRequestHandler``).  *use_tls* selects HTTPS vs plain HTTP
    for the upstream connection.
    """
    host, port = ctx.host, ctx.port
    conn: http.client.HTTPConnection | None = None
    headers_sent = False
    try:
        proxy = _get_upstream_proxy(host, use_tls)
        if proxy is None:
            # Resolve the hostname up front.  If filter_and_forward
            # already resolved (for the private-IP check), reuse that.
            if ctx.resolved_addrs is None:
                try:
                    ctx.resolved_addrs = resolve_host(host)
                except HostResolutionError as exc:
                    writer.send_error(502, str(exc))
                    return 0, -1, None

            conn = _connect_resolved(ctx.resolved_addrs, host, port, use_tls)
        else:
            # Foreman-in-foreman: route through the outer foreman's proxy.
            proxy_host, proxy_port, proxy_headers = proxy
            if use_tls:
                # CONNECT tunnel through the proxy, then TLS to target.
                conn = http.client.HTTPSConnection(
                    proxy_host,
                    proxy_port,
                    timeout=TIMEOUT,
                )
                conn.set_tunnel(host, port, headers=proxy_headers)
            else:
                # Plain HTTP through proxy: connect to proxy, use absolute URL.
                conn = http.client.HTTPConnection(
                    proxy_host, proxy_port, timeout=TIMEOUT
                )
                ctx.path = f"http://{host}:{port}{ctx.path}"
                for hk, hv in proxy_headers.items():
                    ctx.headers[hk.lower()] = hv

        # Host is always forced to the actual target domain (non-negotiable).
        ctx.headers["host"] = host

        assert all(k.islower() for k in ctx.headers)
        if "user-agent" not in ctx.headers:
            ctx.headers["user-agent"] = DEFAULT_USER_AGENT

        ctx.upstream_start = time.monotonic()
        conn.request(
            ctx.method,
            ctx.path,
            body=ctx.body if ctx.body else None,
            headers=ctx.headers,
        )
        resp = conn.getresponse()

        # Build response headers to send to client.
        # Always strip framing headers (Transfer-Encoding, Content-Length)
        # — we control the framing ourselves (validated Content-Length
        # pass-through or chunked re-encoding).
        resp_headers: list[tuple[str, str]] = [
            (k, v)
            for k, v in resp.getheaders()
            if k.lower() not in ("transfer-encoding", "content-length")
        ]

        # Validate Content-Length: must be a non-negative integer.
        # Malformed values (e.g. "12, 15" from duplicates) are rejected
        # and we fall back to chunked framing.
        content_length = parse_content_length(
            resp.getheader("Content-Length"), f"{host}:{port}"
        )

        if content_length is not None:
            resp_headers.append(("Content-Length", str(content_length)))

        writer.send_status_and_headers(
            resp.status,
            resp.reason,
            resp_headers,
            chunked=(content_length is None),
        )
        headers_sent = True
        http_status = resp.status

        if buffer_response:
            # Read entire response into memory, then relay + return it.
            captured_body = bytearray()

            def _capturing_write(data: bytes) -> None:
                captured_body.extend(data)
                writer.write_body(data)

            body_bytes = stream_response_body(
                resp, content_length, _capturing_write, writer.flush
            )
            return http_status, body_bytes, bytes(captured_body)
        else:
            body_bytes = stream_response_body(
                resp, content_length, writer.write_body, writer.flush
            )
            return http_status, body_bytes, None

    except (ConnectionError, ssl.SSLError, OSError) as exc:
        logger.warning("Connection to %s:%d failed: %s", host, port, exc)
        if not headers_sent:
            writer.send_error(status=502, message=f"Failed to connect to {host}:{port}")
        # If headers were already sent, the client sees a truncated
        # response — we can't send a clean error at this point.
        return 0, -2 if headers_sent else -1, None
    except Exception:
        logger.warning("Upstream request to %s:%d failed", host, port, exc_info=True)
        if not headers_sent:
            writer.send_error(status=502, message=f"Failed to connect to {host}:{port}")
        return 0, -2 if headers_sent else -1, None
    finally:
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()


# ---------------------------------------------------------------------------
# Error helpers
# ---------------------------------------------------------------------------


def send_mitm_error(sock: ssl.SSLSocket, status: int, message: str) -> None:
    """Send an HTTP error response through the MITM TLS socket."""
    body = message.encode("utf-8")
    response = (
        f"HTTP/1.1 {status} Error\r\n"
        f"Content-Type: text/plain\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"Connection: close\r\n"
        f"\r\n"
    ).encode("iso-8859-1") + body
    with contextlib.suppress(Exception):
        sock.sendall(response)


# ---------------------------------------------------------------------------
# Capability resolution
# ---------------------------------------------------------------------------


def find_matching_capability(
    session: Session,
    host: str,
    method: str,
    path: str,
) -> Any:
    """Find the capability that matches the request.

    Returns the capability instance, or None if no capability claims it.
    If multiple capabilities match, logs an error and returns None (each
    capability should match on a distinct domain).
    """
    matched = None
    for cap in session.capabilities:
        if cap.matches(host, method, path):
            if matched is not None:
                names = ", ".join(
                    getattr(m, "name", type(m).__name__) for m in (matched, cap)
                )
                logger.error(
                    "[%s] multiple capabilities matched %s %s %s: %s — ignoring all",
                    session.name,
                    method,
                    host,
                    path,
                    names,
                )
                return None
            matched = cap
    return matched


# ---------------------------------------------------------------------------
# Shared request dispatch + forwarding
# ---------------------------------------------------------------------------


def filter_and_forward(
    writer: _ClientWriter,
    ctx: RequestContext,
    *,
    use_tls: bool = True,
) -> tuple[int, int, bytes | None]:
    """Dispatch, filter headers, forward to upstream, audit log, relay response.

    Shared between the MITM (CONNECT) and plain-HTTP proxy paths.  Both
    callers handle request parsing, authentication, body size validation,
    and body reading themselves — this function takes over once a
    ``RequestContext`` is ready.

    Capabilities are matched first; then filtering rulesets; then
    ``internet=True`` passthrough.  If nothing matches and the profile
    has ``internet=False``, an error is sent to the client.

    Returns ``(http_status, response_bytes, response_body)``.
    On blocked or error, returns ``(0, -1, None)``.
    """
    session = ctx.session
    config = session.profile.http_proxy

    # Dispatch: capabilities first, then filtering rulesets.
    # Rulesets are only relevant for internet=False profiles (internet=True
    # with rulesets is rejected at config parse time).
    cap_instance = find_matching_capability(session, ctx.host, ctx.method, ctx.path)
    matched_rule = (
        match_rule(config, ctx.host, ctx.method, ctx.path)
        if cap_instance is None
        else None
    )

    if cap_instance is None and matched_rule is None and not session.profile.internet:
        session.audit_log.log(
            "http_proxy_request",
            host=ctx.host,
            method=ctx.method,
            path=ctx.path,
            allowed=False,
        )
        writer.send_error(403, f"Blocked: {ctx.method} {ctx.path} on {ctx.host}")
        return 0, -1, None

    # Block requests to private/internal IPs when no explicit rule or
    # capability matched.  Capabilities and rulesets are trusted: they
    # explicitly opt in to specific hosts, so if a capability or rule
    # points at a private IP that is intentional.  But for internet=True
    # passthrough, we must prevent the agent from reaching the host,
    # LAN, or other internal services through the proxy.
    #
    # We resolve the hostname here and store the result so that
    # forward_and_stream can pin the connection to the same IP
    # (closing the TOCTOU DNS-rebinding window).
    if cap_instance is None and matched_rule is None:
        try:
            resolved_addrs = resolve_host(ctx.host)
        except HostResolutionError as exc:
            session.audit_log.log(
                "http_proxy_request",
                host=ctx.host,
                method=ctx.method,
                path=ctx.path,
                allowed=False,
            )
            writer.send_error(403, str(exc))
            return 0, -1, None
        for addr in resolved_addrs:
            if is_private_ip(addr):
                session.audit_log.log(
                    "http_proxy_request",
                    host=ctx.host,
                    method=ctx.method,
                    path=ctx.path,
                    allowed=False,
                )
                writer.send_error(403, f"Blocked: {addr} is a private/internal address")
                return 0, -1, None
        ctx.resolved_addrs = resolved_addrs

    buffer_response = False

    if cap_instance is not None:
        # Capability claims this request — implicitly allowed.
        # Raw headers are passed through; the capability does its own filtering.
        buffer_response = cap_instance.forward_request(ctx)
    elif matched_rule is not None:
        # Filtering ruleset matched — allowed but no credential injection.
        allowed = ALLOWED_REQUEST_HEADERS | matched_rule.extra_headers
        ctx.headers = {k: v for k, v in ctx.headers.items() if k in allowed}
    elif session.profile.internet:
        pass  # internet=True, nothing matched: fully transparent passthrough.
    else:
        # Should never happen: internet=False requests with no capability
        # and no ruleset match are blocked above.
        raise AssertionError(
            f"Unreachable: {ctx.method} {ctx.host}{ctx.path} was not blocked, "
            f"matched, or passed through"
        )

    http_status, response_bytes, response_body = forward_and_stream(
        writer,
        ctx,
        use_tls=use_tls,
        buffer_response=buffer_response,
    )

    upstream_error = response_bytes < 0

    _ERROR_LABELS = {
        -1: "upstream_connect_failed",
        -2: "upstream_stream_interrupted",
    }
    error_label: str | None = None
    if upstream_error:
        error_label = _ERROR_LABELS.get(response_bytes, "upstream_error_unknown")

    session.audit_log.log(
        "http_proxy_request",
        host=ctx.host,
        method=ctx.method,
        path=ctx.path,
        allowed=True,
        response_bytes=response_bytes,
        use_tls=use_tls,
        **({"error": error_label} if error_label else {}),
    )

    # Only relay the response to the capability when forwarding succeeded.
    # On connection errors forward_and_stream returns response_bytes == -1.
    if cap_instance is not None and not upstream_error:
        cap_instance.relay_response(ctx, http_status, response_body, response_bytes)

    return http_status, response_bytes, response_body


# ---------------------------------------------------------------------------
# MITM relay loop
# ---------------------------------------------------------------------------


def mitm_relay(
    client_tls: ssl.SSLSocket,
    host: str,
    port: int,
    session: Session,
) -> None:
    """Read plaintext HTTP from the MITM socket, forward to upstream, relay back.

    Supports HTTP/1.1 keep-alive: loops until the client closes or an error occurs.

    All request filtering is enforced here — the CONNECT handler always allows
    the tunnel so we can terminate TLS and see the full request (method + path)
    before deciding whether to allow or block it.
    """
    leftover = b""
    while True:
        # Read one HTTP request from the client.
        # *leftover* carries bytes over-read from the previous recv() that
        # belong to this request (could be part of the headers or body).
        request_line, headers, leftover = read_http_request(
            client_tls, initial_buf=leftover
        )
        if request_line is None:
            break  # client closed

        parts = request_line.split(None, 2)
        if len(parts) < 2:
            break
        method = parts[0]
        path = parts[1]

        # --- Anti-smuggling validation ---
        error = validate_tunnel_request(method, path, headers, host)
        if error is not None:
            session.audit_log.log(
                "http_proxy_request",
                host=host,
                method=method,
                path=path,
                allowed=False,
                reason=error,
            )
            send_mitm_error(client_tls, 400, error)
            break

        # Read request body (validated: no Transfer-Encoding, at most one CL)
        raw_cl = None
        for k, v in headers:
            if k.lower() == "content-length":
                raw_cl = v
                break
        content_length = parse_content_length(raw_cl, f"mitm {host}") or 0

        if content_length > MAX_REQUEST_BODY:
            session.audit_log.log(
                "http_proxy_request",
                host=host,
                method=method,
                path=path,
                allowed=False,
                reason=f"request body too large: {content_length}",
            )
            send_mitm_error(
                client_tls, 413, f"Request body too large ({content_length} bytes)"
            )
            break

        # The header read may have over-read into the body.  Use whatever
        # we already have from *leftover* before reading more from the socket.
        body = b""
        if content_length > 0:
            body = leftover[:content_length]
            leftover = leftover[content_length:]
            if len(body) < content_length:
                body += recv_exact(client_tls, content_length - len(body))

        # --- Build request context, filter headers, forward, audit log ---
        ctx = RequestContext(
            session=session,
            method=method,
            path=path,
            headers={k.lower(): v for k, v in headers},
            body=body,
            host=host,
            port=port,
        )
        writer = RawSocketWriter(client_tls)
        _, response_bytes, _ = filter_and_forward(writer, ctx)

        if response_bytes < 0:
            # Upstream connection failed (error already sent to client)
            break

        # Connection: close means we're done after this response
        connection_close = False
        for k, v in headers:
            if k.lower() == "connection" and v.lower() == "close":
                connection_close = True
                break

        if connection_close:
            break
