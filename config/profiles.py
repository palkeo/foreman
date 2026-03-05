"""Profile definitions.

Example configuration — adapt to your own setup.
"""

from _secrets import secrets

_long_runtime = 3600 * 24

_skills_mount = {
    "source": "~/foreman/skills",
    "dest": "/home/user/.claude/skills",
    "read_only": True,
    "prompt": "",
}
_logs_mount = {
    "source": "~/.local/share/foreman/logs",
    "dest": "/home/user/foreman-logs",
    "read_only": True,
    "prompt": "Foreman session logs from previous runs are available at ~/foreman-logs. "
    "You can read them to review past agent interactions.",
}

# -- Profiles ----------------------------------------------------------------

profiles = {
    "restricted": {
        "persona": "You are Foreman Restricted, an AI assistant for sensitive tasks.",
        "template": "foreman-template-anthropic",
        "internet": False,
        "max_runtime": _long_runtime,
        "rulesets": "all",
        "mount": [_logs_mount, _skills_mount],
        "capabilities": {
            "anthropic": {"type": "anthropic"},
            "memory": {"type": "memory"},
            "forgejo": {
                "type": "forgejo",
                "user": "foreman-restricted",
                "url": "https://forgejo.org/",
                "token": secrets["forgejo_restricted"],
            },
        },
    },
    "open": {
        "persona": "You are Foreman Open, an AI assistant with internet access.",
        "template": "foreman-template-anthropic",
        "internet": True,
        "max_runtime": _long_runtime,
        "mount": [_skills_mount],
        "capabilities": {
            "anthropic": {"type": "anthropic"},
            "memory": {"type": "memory"},
            "forgejo": {
                "type": "forgejo",
                "user": "foreman-open",
                "url": "https://forgejo.org/",
                "token": secrets["forgejo_open"],
            },
        },
    },
}
