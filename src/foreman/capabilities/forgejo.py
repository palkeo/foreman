"""Forgejo capability: Access to forgejo API & repos with git.

Provides a transparent MITM proxy to the Forgejo API and git smart HTTP
with credential injection and action logging.
"""

from __future__ import annotations

import base64
import json
import logging
from typing import Any
from urllib.parse import urlparse

from foreman import incus
from foreman.capabilities import Capability, RequestContext, SetupContext
from foreman.config import ForgejoConfig

logger = logging.getLogger(__name__)


class ForgejoCapability(Capability):
    """Proxies forgejo API requests and sets up git in the container."""

    def __init__(self, name: str, **kwargs: Any) -> None:
        self.name = name
        self.config = ForgejoConfig(**kwargs)
        parsed = urlparse(self.config.url)
        self._domain = parsed.hostname or ""

    def post_start_container(self, ctx: SetupContext) -> None:
        forgejo_host = self._domain

        # Git config: user identity + SSH→HTTPS rewriting.
        # No credential helper needed — the MITM proxy injects auth
        # headers on every request, regardless of what the client sends.
        ssh_url_base = f"ssh://git@{forgejo_host}:2222/"
        https_url_base = f"https://{forgejo_host}/"
        git_config = (
            "[user]\n"
            f"    name = {self.config.user}\n"
            f"    email = {self.config.user}@noreply\n"
            f'[url "{https_url_base}"]\n'
            f"    insteadOf = {ssh_url_base}\n"
        )
        incus.push_bytes(
            ctx.session.container_name,
            git_config.encode(),
            "/home/user/.gitconfig",
            mode="0644",
            uid=1000,
            gid=1000,
        )

    def prompt_notes(self) -> str:
        return (
            f"You have a Forgejo git server at {self.config.url}. "
            "Full API reference in `/swagger.v1.json`. "
            "If a repo is mentioned you should check if it's in forgejo!"
        )

    def matches(
        self,
        host: str,
        method: str,
        path: str,
    ) -> bool:
        # forgejo capability handles most paths on its domain:
        # API, git smart HTTP, raw file downloads, badges, etc.
        if host != self._domain:
            return False
        # Reject admin paths to avoid injecting credentials to
        # forgejo admin endpoints (the bot token should be scoped,
        # but defence-in-depth).
        return not path.startswith("/admin/")

    # --- Transparent proxy handler interface ---

    def forward_request(self, ctx: RequestContext) -> bool:
        """Inject forgejo credentials and log the request.

        Buffers /api/ responses for logging; streams everything else
        (git pack-files can be very large).
        """
        ctx.headers["authorization"] = f"token {self.config.token}"

        ctx.session.audit_log.log(
            "forgejo_request",
            method=ctx.method,
            path=ctx.path,
        )
        return ctx.path.startswith("/api/")

    def relay_response(
        self,
        ctx: RequestContext,
        status: int,
        response_body: bytes | None,
        response_bytes: int,
    ) -> None:
        """Log forgejo response details to the audit log."""
        # Extract interesting fields from JSON API responses.
        extra: dict[str, Any] = {}
        if response_body is not None and status < 400:
            extra = _extract_response_details(response_body)

        if status >= 400:
            logger.warning(
                "[%s] forgejo: %s %s -> %d",
                ctx.session.name,
                ctx.method,
                ctx.path,
                status,
            )

        ctx.session.audit_log.log(
            "forgejo_response",
            method=ctx.method,
            path=ctx.path,
            status=status,
            response_bytes=response_bytes,
            **extra,
        )


def _extract_response_details(body: bytes) -> dict[str, Any]:
    """Extract interesting fields from a forgejo JSON response.

    Returns a dict of extra fields to include in the audit log entry.
    """
    try:
        data = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {}

    if isinstance(data, dict):
        if "iid" in data and "title" in data:
            kind = "mr" if "merge_status" in data else "issue"
            return {"kind": kind, "iid": data["iid"], "title": data["title"]}
        if "web_url" in data and "name" in data:
            return {"project": data["name"]}
    elif isinstance(data, list) and len(data) > 0:
        return {"result_count": len(data)}

    return {}
