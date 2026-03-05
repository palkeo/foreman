# Telegram Integration Template

Builds an Incus container that bridges Telegram messages to foreman sessions via the sandboxed integration protocol.

## Architecture

```
Telegram Bot API (HTTPS) <--> python-telegram-bot <--> worker.py <-TCP-> foreman
                              (all inside the container)
```

Unlike the Signal integration, Telegram needs no sidecar services.  The
`python-telegram-bot` library talks directly to the Telegram Bot API over
HTTPS.  The container runs a single service:

- **foreman-sandbox-worker** — Bridges Telegram events to the foreman sandbox protocol over TCP

## Quick Start

### 1. Create a Telegram bot

1. Open Telegram and message [@BotFather](https://t.me/BotFather)
2. Send `/newbot` and follow the prompts
3. Copy the bot token (looks like `123456789:ABCdefGhIJKlmNoPQRsTUVwxyZ`)
4. **Disable group privacy** if you want the bot to see all messages in groups:
   - Send `/mybots` to @BotFather → select your bot → Bot Settings → Group Privacy → Turn off

### 2. Build the template

```bash
./build.sh --type container   # or --type vm
```

### 3. Create an instance

```bash
incus copy foreman-template-telegram my-telegram-bot
```

### 4. Configure foreman

Add to your foreman config:

```python
integrations = [
    {
        "type": "sandboxed",
        "profile": "my-profile",
        "container": "my-telegram-bot",
        "bot_token": "123456789:ABCdefGhIJKlmNoPQRsTUVwxyZ",
        "allowed_user_ids": [12345678],
        "allowed_group_ids": [-1001234567890],
    },
]
```

**Security**: `allowed_user_ids` and `allowed_group_ids` are **mandatory whitelists**.
The bot will silently ignore messages from any user or group not in these lists.
To find your Telegram user ID, message [@userinfobot](https://t.me/userinfobot).
Group IDs can be found by adding [@raw_data_bot](https://t.me/raw_data_bot) to a group temporarily.

**Optional settings** (apply to any sandboxed integration, not just Telegram):

| Setting | Default | Description |
|---------|---------|-------------|
| `max_file_size` | `52428800` (50 MB) | Maximum size per file for attachment relay |
| `max_session_bytes` | `209715200` (200 MB) | Maximum total attachment bytes per session |

### 5. Start foreman

Foreman will start/stop the container automatically.

## Attachments

Files are supported bidirectionally:

- **Incoming** (user sends photo/document to the bot):
  The worker downloads the file and saves it to `/tmp/foreman_uploads/` inside the container.
  The message content references the local path (e.g., `[photo.jpg](/tmp/foreman_uploads/abc123/photo.jpg)`).
  Foreman relays the file into the session container so the agent can read it.

- **Outgoing** (agent sends a file back):
  The agent writes a file under `/tmp/foreman_uploads/` and references it in its reply.
  Foreman relays the file into the worker container, and the worker sends it via Telegram.

Limits: 50 MB per file, 200 MB per session.

## Troubleshooting

```bash
# Check service status
incus exec my-telegram-bot -- systemctl status foreman-sandbox-worker

# View logs
incus exec my-telegram-bot -- journalctl -u foreman-sandbox-worker -f

# Test the bot token
incus exec my-telegram-bot -- /opt/foreman-sandbox-worker/venv/bin/python3 -c "
import asyncio
from telegram import Bot
async def main():
    bot = Bot('YOUR_TOKEN')
    me = await bot.get_me()
    print(f'Bot: @{me.username} (id={me.id})')
asyncio.run(main())
"
```
