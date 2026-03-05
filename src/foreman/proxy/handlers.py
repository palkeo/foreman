"""CONNECT and plain-HTTP proxy handlers.

Called from ``api/server.py``'s ``do_CONNECT`` and routing logic.
"""

from __future__ import annotations

import base64
import contextlib
import logging
import ssl
from typing import TYPE_CHECKING, Any

from foreman.capabilities import RequestContext
from foreman.proxy.ca import get_ca
from foreman.proxy.proxy_utils import parse_content_length
from foreman.proxy.relay import (
    MAX_REQUEST_BODY,
    HandlerWriter,
    filter_and_forward,
    mitm_relay,
)

if TYPE_CHECKING:
    from foreman.session import Session

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# CONNECT handler (called from api/server.py do_CONNECT)
# ---------------------------------------------------------------------------


def handle_connect(handler: Any) -> None:
    """Handle an HTTP CONNECT request with MITM TLS interception.

    1. Authenticate via Proxy-Authorization: Basic (session secret as username)
    2. Send 200 Connection Established (always — we need to terminate TLS to
       see the actual request before deciding whether to allow it)
    3. Wrap client socket with TLS (presenting a foreman-signed cert for the domain)
    4. Read plaintext HTTP requests from the decrypted stream
    5. Check capabilities, filtering rulesets, and internet flag per-request
       inside mitm_relay (where method + path are visible)
    6. Forward allowed requests to the real upstream over HTTPS
    7. Relay responses back over the MITM TLS connection
    8. Audit log every request (allowed and blocked)
    """
    # 1. Parse host:port from CONNECT target
    target = handler.path
    host, _, port_str = target.partition(":")
    try:
        port = int(port_str) if port_str else 443
        if not (1 <= port <= 65535):
            raise ValueError(f"port out of range: {port}")
    except ValueError:
        proxy_error(handler, 400, f"Invalid CONNECT port: {port_str!r}")
        return

    # 2. Authenticate via Proxy-Authorization
    session = _authenticate_proxy(handler)
    if session is None:
        return  # error already sent

    # Always allow CONNECT so we can terminate TLS and see the full
    # request (method + path) before deciding whether to block.
    # Actual filtering happens in mitm_relay().
    session.audit_log.log(
        "http_proxy_connect",
        host=host,
        port=port,
    )

    # 3. Send 200 Connection Established
    handler.send_response(200, "Connection Established")
    handler.end_headers()

    # The socket is now consumed by the TLS tunnel — tell the HTTP/1.1
    # keep-alive loop not to try reading another request afterwards.
    handler.close_connection = True

    # 4. MITM: wrap client socket with TLS (we present as the target domain)
    ca = get_ca()
    server_ctx = ca.get_server_ssl_context(host)

    try:
        client_tls = server_ctx.wrap_socket(
            handler.connection,
            server_side=True,
        )
    except ssl.SSLError as e:
        logger.warning("TLS handshake failed for %s: %s", host, e)
        return

    # 5-8. Read HTTP requests from the MITM stream and forward them.
    # All filtering (capabilities, rulesets, internet flag) happens inside
    # mitm_relay where the full request (method + path) is visible.
    try:
        mitm_relay(client_tls, host, port, session)
    except (OSError, ConnectionError, ssl.SSLError):
        logger.debug(
            "MITM relay ended for %s:%d (connection closed)", host, port, exc_info=True
        )
    except Exception:
        logger.warning(
            "MITM relay ended for %s:%d with unexpected error",
            host,
            port,
            exc_info=True,
        )
    finally:
        with contextlib.suppress(Exception):
            client_tls.close()


# ---------------------------------------------------------------------------
# Plain HTTP forward proxy (non-CONNECT)
# ---------------------------------------------------------------------------


def handle_plain_http_proxy(handler: Any) -> None:
    """Handle a plain HTTP proxy request (absolute-form URI).

    When a client sends ``GET http://host/path HTTP/1.1`` through the proxy,
    the path is an absolute URI.  This function authenticates, checks the
    rules, and forwards the request to the upstream server over plain HTTP.

    For ``internet=True`` profiles, unmatched requests are passed through
    transparently (no header filtering).  For ``internet=False``, unmatched
    requests are blocked.

    Called from ``server.py`` when the request path starts with ``http://``.
    """
    from urllib.parse import urlparse

    parsed = urlparse(handler.path)
    host = parsed.hostname or ""
    port = parsed.port or 80
    path = parsed.path
    if parsed.query:
        path = f"{path}?{parsed.query}"
    method = handler.command

    # Authenticate via Proxy-Authorization.
    session = _authenticate_proxy(handler)
    if session is None:
        return  # error already sent

    # Read request body if present.
    content_length = (
        parse_content_length(handler.headers.get("Content-Length"), f"proxy {host}")
        or 0
    )
    if content_length > MAX_REQUEST_BODY:
        session.audit_log.log(
            "http_proxy_request",
            host=host,
            method=method,
            path=path,
            allowed=False,
            reason=f"request body too large: {content_length}",
        )
        proxy_error(handler, 413, f"Request body too large ({content_length} bytes)")
        return

    body = handler.rfile.read(content_length) if content_length else b""

    # --- Build request context, filter headers, forward, audit log ---
    # Strip hop-by-hop proxy headers before forwarding — these are
    # between the client and the proxy, not meant for upstream.
    # proxy-authorization contains the session secret and must never leak.
    raw_headers = {k.lower(): v for k, v in handler.headers.items()}
    raw_headers.pop("proxy-authorization", None)
    raw_headers.pop("proxy-connection", None)

    ctx = RequestContext(
        session=session,
        method=method,
        path=path,
        headers=raw_headers,
        body=body,
        host=host,
        port=port,
    )
    writer = HandlerWriter(handler)
    filter_and_forward(writer, ctx, use_tls=False)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _authenticate_proxy(handler: Any) -> Session | None:
    """Extract session from Proxy-Authorization: Basic header.

    The proxy URL embeds the session secret as the username:
    ``http://{secret}:x@{host}:{port}``

    Returns the Session, or None (error response already sent).
    """
    auth = handler.headers.get("Proxy-Authorization", "")
    if not auth.startswith("Basic "):
        proxy_error(handler, 407, "Proxy authentication required")
        return None

    try:
        decoded = base64.b64decode(auth[6:]).decode("utf-8")
    except Exception:
        proxy_error(handler, 407, "Invalid proxy auth encoding")
        return None

    # Format: secret:x (or secret:anything)
    secret, _, _ = decoded.partition(":")
    if not secret:
        proxy_error(handler, 407, "Missing proxy credentials")
        return None

    session = handler.session_manager.get_session(secret)
    if session is None:
        proxy_error(handler, 407, "Invalid proxy session secret")
        return None

    handler._session_name = session.name
    return session


def proxy_error(handler: Any, status: int, message: str) -> None:
    """Send an error response for a proxy request."""
    body = message.encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "text/plain")
    handler.send_header("Content-Length", str(len(body)))
    if status == 407:
        handler.send_header("Proxy-Authenticate", 'Basic realm="Foreman Proxy"')
    handler.end_headers()
    handler.wfile.write(body)
