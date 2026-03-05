"""Built-in proxy rulesets.

Each ruleset is a named collection of :class:`~foreman.config.HttpProxyRule`
entries.  Profiles reference rulesets by name (e.g. ``"pypi"``, ``"github"``)
instead of inlining the rules, keeping the configuration DRY.

The special name ``"all"`` is a meta-ruleset that expands to every built-in
ruleset.

This module is intentionally kept as pure data so that it can be
reloaded at runtime via ``importlib.reload()`` when the file is edited.
See :mod:`~foreman.proxy.rulesets_utils` for the
resolution and hot-reload logic.
"""

from __future__ import annotations

from foreman.config import HttpProxyRule

# ---------------------------------------------------------------------------
# Built-in rulesets
# ---------------------------------------------------------------------------

#: Mapping from ruleset name to its rules.
#: The default methods for HttpProxyRule are GET and HEAD.  Rules that
#: need other methods (e.g. POST) must specify them explicitly.
BUILTIN_RULESETS: dict[str, tuple[HttpProxyRule, ...]] = {
    "pypi": (
        HttpProxyRule(
            domain_glob="pypi.org",
            path_regex="/simple/.*",
        ),
        HttpProxyRule(
            domain_glob="files.pythonhosted.org",
        ),
    ),
    "github": (
        HttpProxyRule(
            domain_glob="github.com",
            path_regex=r"/[^/]+/[^/]+/info/refs\?service=git-upload-pack",
            methods=["GET"],
        ),
        HttpProxyRule(
            domain_glob="github.com",
            path_regex="/[^/]+/[^/]+/git-upload-pack",
            methods=["POST"],
        ),
    ),
    "apt": (
        HttpProxyRule(
            domain_glob="deb.debian.org",
        ),
        HttpProxyRule(
            domain_glob="security.debian.org",
        ),
    ),
    "docker": (
        # Docker Hub requires a Bearer token even for public/anonymous pulls.
        # The token is obtained from auth.docker.io and then sent as
        # "Authorization: Bearer <token>" to registry-1.docker.io.
        # Without forwarding it, the registry returns 401 for every request.
        HttpProxyRule(
            domain_glob="registry-1.docker.io",
            path_regex="/v2/.*",
            extra_headers=["authorization"],
        ),
        # Anonymous token endpoint — no credentials forwarded here.
        HttpProxyRule(
            domain_glob="auth.docker.io",
        ),
        # CDN targets for blob download redirects.
        HttpProxyRule(
            domain_glob="production.cloudflare.docker.com",
        ),
        HttpProxyRule(
            domain_glob="docker-images-prod.*.r2.cloudflarestorage.com",
        ),
    ),
}
