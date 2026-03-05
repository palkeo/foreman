"""Shared HTTP proxy helpers for capability modules.

Provides two forwarding modes:

* **Buffered** — :func:`fetch_upstream` / :func:`forward_upstream` read the
  entire response into memory before relaying.  Use when you need to inspect
  or rewrite the response body (e.g. URL rewriting, 401 retry logic).
  Capped at :data:`MAX_RESPONSE_BODY` to prevent memory exhaustion.

* **Streaming** — :func:`stream_upstream` reads the response in 64 KiB chunks
  and writes each chunk directly to the client socket.  Use for potentially
  large responses (database result sets, git pack-files, etc.) where the
  body does not need post-processing.
"""

from __future__ import annotations

import contextlib
import http.client
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

if TYPE_CHECKING:
    from foreman.session import Session

logger = logging.getLogger(__name__)

TIMEOUT = 600

# ---------------------------------------------------------------------------
# Size limits
# ---------------------------------------------------------------------------

#: Maximum response body size for the *buffered* path (fetch_upstream /
#: forward_upstream).  Responses exceeding this are rejected (the caller
#: receives ``None``, which triggers a 502) to prevent memory exhaustion.
#: Callers that expect larger responses should use :func:`stream_upstream`
#: instead.
MAX_RESPONSE_BODY = 100 * 1024 * 1024  # 100 MB

#: Chunk size for streaming responses to the client.
STREAM_CHUNK_SIZE = 64 * 1024  # 64 KiB

#: Response framing headers that must never be forwarded from upstream.
#: We control framing ourselves (Content-Length or chunked re-encoding),
#: so passing these through would create duplicate/conflicting framing —
#: a classic HTTP smuggling vector.
_FRAMING_HEADERS = frozenset({"transfer-encoding", "content-length"})


def check_forward_response_headers(headers: tuple[str, ...]) -> None:
    """Raise ValueError if *headers* contains framing headers we control."""
    conflict = _FRAMING_HEADERS & frozenset(headers)
    if conflict:
        msg = (
            f"forward_response_headers must not include framing headers "
            f"(got {conflict}); these are managed by the proxy itself"
        )
        raise ValueError(msg)


def parse_content_length(raw: str | None, label: str) -> int | None:
    """Validate a Content-Length header value.

    Returns the parsed non-negative integer, or ``None`` if the value is
    absent, malformed, or negative.  Used by both :func:`stream_upstream`
    and ``http_proxy.relay.forward_and_stream`` to avoid duplicating
    validation logic.
    """
    if raw is None:
        return None
    try:
        value = int(raw)
        if value < 0:
            raise ValueError("negative Content-Length")
        return value
    except ValueError:
        logger.warning(
            "%s: invalid Content-Length %r, falling back to chunked",
            label,
            raw,
        )
        return None


def stream_response_body(
    resp: http.client.HTTPResponse,
    content_length: int | None,
    write: Callable[[bytes], None],
    flush: Callable[[], None],
) -> int:
    """Read chunks from *resp* and write them to the client via *write*.

    Handles both framing modes:

    * **Content-Length** (*content_length* is not ``None``): writes raw body
      bytes through *write*.
    * **Chunked** (*content_length* is ``None``): re-encodes as HTTP/1.1
      chunked transfer encoding (chunk-size + CRLF + data + CRLF, terminated
      by a zero-length chunk).

    Returns the total number of response body bytes read from upstream.
    """
    total = 0
    if content_length is not None:
        while True:
            chunk = resp.read(STREAM_CHUNK_SIZE)
            if not chunk:
                break
            write(chunk)
            total += len(chunk)
    else:
        while True:
            chunk = resp.read(STREAM_CHUNK_SIZE)
            if not chunk:
                break
            write(f"{len(chunk):x}\r\n".encode("ascii"))
            write(chunk)
            write(b"\r\n")
            total += len(chunk)
        write(b"0\r\n\r\n")
    flush()
    return total


# ---------------------------------------------------------------------------
# Authentication helpers
# ---------------------------------------------------------------------------


def authenticate_bearer(handler: Any, capability_name: str) -> Session | None:
    """Authenticate a request using a Bearer token from the Authorization header.

    Extracts the session secret, looks up the session, and verifies that
    the capability is configured on the session's profile.

    Returns the Session, or None (error response already sent).
    """
    auth = handler.headers.get("Authorization", "")
    secret = ""
    if auth.startswith("Bearer "):
        secret = auth[7:]

    if not secret:
        handler._error(401, "Missing Authorization: Bearer header")
        return None

    session = handler.session_manager.get_session(secret)
    if session is None:
        handler._error(401, "Invalid session secret")
        return None

    if getattr(session.profile, capability_name) is None:
        logger.warning("Session %s: %s not configured", session, capability_name)
        handler._error(
            403, f"{capability_name.title()} API not configured for this profile"
        )
        return None

    handler._session_name = session.name
    return session


def forward_client_headers(
    handler: Any,
    auth_headers: dict[str, str],
    extra: tuple[str, ...] = (),
) -> dict[str, str]:
    """Build upstream request headers: auth headers plus forwarded client headers.

    Always forwards ``content-type``, ``accept``, and ``user-agent`` from the
    client request.  Pass *extra* to forward additional headers.
    """
    headers = dict(auth_headers)
    for key in ("content-type", "accept", "user-agent", *extra):
        val = handler.headers.get(key)
        if val:
            headers[key] = val
    return headers


class UpstreamResponse:
    """Captured upstream response (status + body + headers) not yet sent to client."""

    __slots__ = ("body", "headers", "status")

    def __init__(
        self, status: int, body: bytes, headers: list[tuple[str, str]]
    ) -> None:
        self.status = status
        self.body = body
        self.headers = headers


def upstream_url_prefix(url: str) -> str:
    """Extract the path prefix from an upstream URL.

    When proxying through another foreman instance, the upstream URL may
    include a path prefix that must be prepended to each request path.

    Example::

        >>> upstream_url_prefix("http://proxy:8080/api")
        '/api'
        >>> upstream_url_prefix("https://api.example.com")
        ''
    """
    return urlparse(url).path.rstrip("/")


# ---------------------------------------------------------------------------
# Buffered upstream helpers (capped at MAX_RESPONSE_BODY)
# ---------------------------------------------------------------------------


def fetch_upstream(
    *,
    method: str,
    upstream_url: str,
    path: str,
    body: bytes,
    headers: dict[str, str],
    error_label: str = "upstream API",
    max_response_size: int = MAX_RESPONSE_BODY,
) -> UpstreamResponse | None:
    """Send a request to an upstream server and return the response without relaying it.

    The *path* is sent as-is — callers are responsible for prepending any
    URL path prefix (see :func:`upstream_url_prefix`).

    The response body is capped at *max_response_size* bytes (default
    :data:`MAX_RESPONSE_BODY`) to prevent memory exhaustion.  If the
    upstream response exceeds this limit, the body is discarded and
    ``None`` is returned (same as a connection error).  For large
    downloads use :func:`stream_upstream` instead.

    Returns an :class:`UpstreamResponse`, or ``None`` on connection
    error or oversized response.
    """
    parsed = urlparse(upstream_url)
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == "https" else 80)

    conn = (
        http.client.HTTPSConnection(host, port, timeout=TIMEOUT)
        if parsed.scheme == "https"
        else http.client.HTTPConnection(host, port, timeout=TIMEOUT)
    )
    try:
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        resp_body = resp.read(max_response_size + 1)
        if len(resp_body) > max_response_size:
            logger.warning(
                "%s response exceeded %d byte limit, rejecting",
                error_label,
                max_response_size,
            )
            return None
        return UpstreamResponse(resp.status, resp_body, resp.getheaders())
    except Exception:
        logger.exception("%s proxy error", error_label)
        return None
    finally:
        conn.close()


def relay_response(
    handler: Any,
    upstream_resp: UpstreamResponse,
    forward_response_headers: tuple[str, ...] = ("content-type",),
) -> None:
    """Send an :class:`UpstreamResponse` to the client handler."""
    check_forward_response_headers(forward_response_headers)
    handler.send_response(upstream_resp.status)
    for key, val in upstream_resp.headers:
        if key.lower() in forward_response_headers:
            handler.send_header(key, val)
    handler.send_header("Content-Length", str(len(upstream_resp.body)))
    handler.end_headers()
    handler.wfile.write(upstream_resp.body)


def forward_upstream(
    *,
    handler: Any,
    method: str,
    upstream_url: str,
    path: str,
    body: bytes,
    headers: dict[str, str],
    forward_response_headers: tuple[str, ...] = ("content-type",),
    rewrite_body: Callable[[bytes], bytes] | None = None,
    error_label: str = "upstream API",
) -> tuple[int, bytes] | None:
    """Forward a request to an upstream server and relay the response.

    Convenience wrapper around :func:`fetch_upstream` + :func:`relay_response`.

    Returns ``(status, response_body)`` on success, or ``None`` when a
    connection error occurred (a 502 has already been sent to the client).
    """
    upstream_resp = fetch_upstream(
        method=method,
        upstream_url=upstream_url,
        path=path,
        body=body,
        headers=headers,
        error_label=error_label,
    )
    if upstream_resp is None:
        handler._error(502, f"Failed to proxy to {error_label}")
        return None

    if rewrite_body is not None:
        upstream_resp.body = rewrite_body(upstream_resp.body)

    relay_response(handler, upstream_resp, forward_response_headers)
    return upstream_resp.status, upstream_resp.body


# ---------------------------------------------------------------------------
# Streaming upstream helper
# ---------------------------------------------------------------------------


def stream_upstream(
    *,
    handler: Any,
    method: str,
    upstream_url: str,
    path: str,
    body: bytes,
    headers: dict[str, str],
    forward_response_headers: tuple[str, ...] = ("content-type",),
    error_label: str = "upstream API",
) -> tuple[int, int] | None:
    """Forward a request to an upstream server and stream the response back.

    The *path* is sent as-is — callers are responsible for prepending any
    URL path prefix (see :func:`upstream_url_prefix`).

    Unlike :func:`forward_upstream`, this does **not** buffer the response
    body in memory.  Chunks of :data:`STREAM_CHUNK_SIZE` bytes are read from
    upstream and written directly to the client socket, relying on TCP
    back-pressure to throttle.

    Returns ``(status, response_bytes)`` on success, or ``None`` when a
    connection error occurred (a 502 has already been sent to the client).
    """
    check_forward_response_headers(forward_response_headers)
    parsed = urlparse(upstream_url)
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == "https" else 80)

    conn: http.client.HTTPConnection | None = None
    headers_sent = False
    try:
        conn = (
            http.client.HTTPSConnection(host, port, timeout=TIMEOUT)
            if parsed.scheme == "https"
            else http.client.HTTPConnection(host, port, timeout=TIMEOUT)
        )
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()

        # Determine framing: pass through Content-Length if upstream
        # provided a valid one, otherwise re-encode as chunked.
        content_length = parse_content_length(
            resp.getheader("Content-Length"), error_label
        )

        # Send status + filtered response headers to client.
        handler.send_response(resp.status, resp.reason)
        for key, val in resp.getheaders():
            if key.lower() in forward_response_headers:
                handler.send_header(key, val)

        if content_length is not None:
            handler.send_header("Content-Length", str(content_length))
        else:
            handler.send_header("Transfer-Encoding", "chunked")
        handler.end_headers()
        headers_sent = True

        total = stream_response_body(
            resp, content_length, handler.wfile.write, handler.wfile.flush
        )

        if content_length is not None and total != content_length:
            # Mismatch — close connection to prevent keep-alive desync.
            logger.warning(
                "%s: Content-Length mismatch: declared %d, sent %d",
                error_label,
                content_length,
                total,
            )
            handler.close_connection = True
        return resp.status, total

    except Exception:
        logger.exception("%s proxy error", error_label)
        if not headers_sent:
            with contextlib.suppress(Exception):
                handler._error(502, f"Failed to proxy to {error_label}")
        else:
            # Headers were already sent — the client sees a truncated
            # response.  Close the connection to prevent keep-alive desync.
            handler.close_connection = True
        return None
    finally:
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()


def build_path(path: str, query: str) -> str:
    """Combine a URL path and query string."""
    if query:
        return f"{path}?{query}"
    return path
