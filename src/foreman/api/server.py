"""HTTP API server: routing, authentication, and response helpers."""

from __future__ import annotations

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from foreman.api.session import handle_session_api
from foreman.capabilities import Capability
from foreman.proxy import handle_connect, handle_plain_http_proxy
from foreman.proxy.proxy_utils import parse_content_length
from foreman.session import SessionManager

logger = logging.getLogger(__name__)


class ForemanHTTPHandler(BaseHTTPRequestHandler):
    """HTTP handler for the Foreman API.

    Routes are dispatched here; capability modules handle API proxy requests.
    """

    # HTTP/1.1 enables keep-alive by default, which is required for the
    # proxy 407 challenge-response flow: git/curl sends CONNECT without
    # credentials, receives 407, and retries with Proxy-Authorization on
    # the same connection.
    protocol_version = "HTTP/1.1"

    session_manager: SessionManager
    capability_types: list[type[Capability]]

    # Max request body size (50 MB)
    MAX_BODY_SIZE = 50 * 1024 * 1024

    def _read_body(self, max_size: int | None = None) -> bytes | None:
        """Read request body with size limit. Returns None if too large."""
        limit = max_size or self.MAX_BODY_SIZE
        content_length = (
            parse_content_length(self.headers.get("Content-Length"), "api") or 0
        )
        if content_length > limit:
            self._error(413, "Request body too large")
            return None
        return self.rfile.read(content_length) if content_length else b""

    def log_message(self, format: str, *args) -> None:
        logger.debug(format, *args)

    def handle(self):
        try:
            super().handle()
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
            # Client disconnected on a keep-alive connection.
            # Per-connection state set during request handling:
            #   _session_name: set by auth helpers after successful auth
            #   self.command/self.path: set by BaseHTTPRequestHandler
            session = getattr(self, "_session_name", None)
            prev = getattr(self, "command", None)
            parts = []
            if session:
                parts.append(f"session={session}")
            if prev:
                parts.append(f"after {self.command} {self.path}")
            context = ", ".join(parts) or "before first request"
            logger.debug(
                "Keep-alive connection from %s closed (%s)",
                self.client_address[0],
                context,
            )

    # -- capability dispatch ---------------------------------------------------

    def _dispatch_capability(self, method: str, path: str, query: str) -> bool:
        """Try to dispatch to a capability handler. Returns True if handled."""
        for cap_cls in self.capability_types:
            for route in cap_cls.api_routes():
                if method in route.methods and route.matches(path):
                    cap_cls.handle_api(self, method, path, query)
                    return True
        return False

    # -- routing ---------------------------------------------------------------

    def _route(self, method: str) -> None:
        """Central routing for all non-CONNECT methods.

        Plain HTTP proxy requests use absolute-form URIs
        (``GET http://host/path``).  We detect them and handle as a
        forward-proxy request *before* trying capability/session dispatch.
        """
        if self.path.startswith("http://"):
            handle_plain_http_proxy(self)
            return

        parsed = urlparse(self.path)
        path = parsed.path
        if path.startswith("/session/") and method in ("GET", "POST"):
            handle_session_api(self, method, path)
        elif not self._dispatch_capability(method, path, parsed.query):
            self._error(404, "Not found")

    def do_GET(self) -> None:
        self._route("GET")

    def do_POST(self) -> None:
        self._route("POST")

    def do_PUT(self) -> None:
        self._route("PUT")

    def do_DELETE(self) -> None:
        self._route("DELETE")

    def do_CONNECT(self) -> None:
        """Handle HTTP CONNECT (forward proxy tunneling).

        Delegates to the http_proxy capability's handle_connect().
        """
        handle_connect(self)

    # -- auth helpers ----------------------------------------------------------

    def _authenticate_bearer(self):
        """Extract secret from Authorization: Bearer header, return Session."""
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            self._error(401, "Missing or invalid Authorization header")
            return None
        secret = auth[7:]
        session = self.session_manager.get_session(secret)
        if session is None:
            self._error(401, "Invalid session secret")
            return None
        self._session_name = session.name
        return session

    # -- response helpers ------------------------------------------------------

    def _json_response(self, status: int, body: dict) -> None:
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _error(self, status: int, message: str) -> None:
        self._json_response(status, {"error": message})


def start_api_server(
    session_manager: SessionManager,
    port: int,
    capability_types: list[type[Capability]] | None = None,
) -> ThreadingHTTPServer:
    """Start the API server in a daemon thread.

    Returns the server instance (call .shutdown() to stop).
    """
    handler_class = type(
        "BoundForemanHandler",
        (ForemanHTTPHandler,),
        {
            "session_manager": session_manager,
            "capability_types": capability_types or [],
        },
    )
    # NOTE: Binds to 0.0.0.0 (all interfaces).  Ideally we'd bind only
    # to the Incus bridge IP so the API isn't reachable on the host's
    # public interface.  In practice:
    # - the host is likely to firewall it anyway.
    # - On multi-VLAN/multi-bridge dev setups, a single bind address
    #   doesn't work (there's a bridge per profile).
    # If this becomes a concern, bind to each bridge IP discovered at
    # startup (one ThreadingHTTPServer per address, or SO_BINDTODEVICE).
    server = ThreadingHTTPServer(("0.0.0.0", port), handler_class)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    logger.info("Foreman API server listening on 0.0.0.0:%d", port)
    return server
