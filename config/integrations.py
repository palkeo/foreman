"""Integration definitions.

Example configuration — adapt to your own services.
"""

from _secrets import secrets

integrations = [
    {
        "type": "cron",
        "profile": "restricted",
        "cron_dir": "~/foreman/crons",
    },
    # Example integration to have signal chats.
    # {
    #     "type": "sandboxed",
    #     "profile": "open",
    #     "port": 8090,
    #     "container": "foreman-signal-open",
    #     "phone_number": "+123456789",
    #     "allowed_senders": [
    #         "ffffffff-ffff-ffff-ffff-ffffffffffff",
    #     ],
    #     "allowed_group_ids": [],
    # },
    # Example web server.
    {
        "type": "web_server",
        "profile": "restricted",
        "port": 8000,
        "username": "palkeo",
        "password": secrets["web_server"],
    },
]
