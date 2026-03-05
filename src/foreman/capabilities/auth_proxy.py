"""Generic auth proxy capability: inject credentials for any service.

Config-driven capability for services that just need auth header
injection, env vars, and optional prompt notes.  Supports Bearer
tokens and Basic auth.

Example config::

    "docs": {
        "type": "auth_proxy",
        "url": "https://docs.example.com",
        "path_regex": "/api/.*",
        "auth": {"bearer": "<token>"},
        "env": {"DOCS_API_URL": "https://docs.example.com/api"},
        "prompt": "You have access to the docs API.",
    },
    "registry": {
        "type": "auth_proxy",
        "url": "https://registry.example.com",
        "path_regex": "/v2/.*",
        "auth": {"basic": {"user": "foreman", "password": "<token>"}},
    },
"""

from __future__ import annotations

import base64
import logging
import re
from typing import Any
from urllib.parse import urlparse

from foreman.capabilities import Capability, RequestContext, SetupContext

logger = logging.getLogger(__name__)


class AuthProxyCapability(Capability):
    """Generic transparent proxy with credential injection."""

    def __init__(self, name: str, **kwargs: Any) -> None:
        self.name = name
        self.url: str = kwargs["url"]
        self.auth: dict[str, Any] = kwargs.get("auth", {})
        self.path_regex: str = kwargs.get("path_regex", ".+")
        self.methods: list[str] | None = kwargs.get("methods")
        self._env: dict[str, str] = kwargs.get("env", {})
        self._prompt: str = kwargs.get("prompt", "")
        # Pre-compile for matches().
        parsed = urlparse(self.url)
        self._domain: str = parsed.hostname or ""
        self._path_compiled: re.Pattern[str] = re.compile(self.path_regex)
        self._methods_set: frozenset[str] | None = (
            frozenset(m.upper() for m in self.methods) if self.methods else None
        )

    def env_vars(self, ctx: SetupContext) -> dict[str, str]:
        return dict(self._env)

    def prompt_notes(self) -> str:
        return self._prompt

    def matches(
        self,
        host: str,
        method: str,
        path: str,
    ) -> bool:
        if host != self._domain:
            return False
        if not self._path_compiled.fullmatch(path):
            return False
        return not (self._methods_set and method.upper() not in self._methods_set)

    # --- Transparent proxy handler interface ---

    def forward_request(self, ctx: RequestContext) -> bool:
        """Inject auth credentials into the request."""
        if "bearer" in self.auth:
            token = self.auth["bearer"]
            if not token.startswith("Bearer "):
                token = f"Bearer {token}"
            ctx.headers["authorization"] = token
        elif "basic" in self.auth:
            basic = self.auth["basic"]
            creds = base64.b64encode(
                f"{basic['user']}:{basic['password']}".encode()
            ).decode()
            ctx.headers["authorization"] = f"Basic {creds}"
        elif "header" in self.auth:
            # Arbitrary headers: {"header": {"X-Custom": "value"}}
            for k, v in self.auth["header"].items():
                ctx.headers[k.lower()] = v

        logger.debug(
            "[%s] %s: %s %s",
            ctx.session.name,
            self.name,
            ctx.method,
            ctx.path,
        )
        return False

    def relay_response(
        self,
        ctx: RequestContext,
        status: int,
        response_body: bytes | None,
        response_bytes: int,
    ) -> None:
        """Log the response."""
        if status >= 400:
            logger.warning(
                "[%s] %s: %s %s -> %d",
                ctx.session.name,
                self.name,
                ctx.method,
                ctx.path,
                status,
            )
        ctx.session.audit_log.log(
            f"{self.name}_request",
            method=ctx.method,
            path=ctx.path,
            status=status,
            response_bytes=response_bytes,
        )
