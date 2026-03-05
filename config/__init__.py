"""Foreman configuration.

Split into:
- _secrets.py: loads secrets from TOML (prefixed to avoid shadowing stdlib)
- profiles.py: profile definitions (shared fragments + profiles dict)
- integrations.py: integration definitions
- rulesets.py: built-in proxy rulesets
"""

from integrations import integrations  # noqa: F401
from profiles import profiles  # noqa: F401

server = {"port": 8080, "channel_port": 8081}
