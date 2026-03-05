# Signal Integration Template

Builds an Incus container that bridges Signal messages to foreman sessions via the sandboxed integration protocol.

## Architecture

```
Signal Network <--> signal-cli <--> signal-cli-rest-api (:8080) <--> worker.py <-TCP-> foreman
                                     (all inside the container)
```

The container runs two services:
- **signal-cli-rest-api** -- REST/WebSocket API wrapping signal-cli (port 8080, localhost only)
- **foreman-sandbox-worker** -- Connects to signal-cli-rest-api's websocket, bridges Signal events to the foreman sandbox protocol over TCP

The worker uses aiohttp to talk directly to signal-cli-rest-api (no signalbot dependency).

## Quick Start

### 1. Build the template

```bash
./build.sh --type container   # or --type vm
```

### 2. Create and start an instance

```bash
incus copy foreman-template-signal my-signal-bot
incus start my-signal-bot
```

### 3. Set up a Signal account

**Option A: Link as secondary device** (recommended -- uses your existing Signal number)

```bash
incus exec my-signal-bot -- signal-account-link
```

This prints a URL for a QR code. To view the QR code:
- Forward port 8080: `incus config device add my-signal-bot proxy8080 proxy listen=tcp:0.0.0.0:18080 connect=tcp:127.0.0.1:8080`
- Open `http://<host>:18080/v1/qrcodelink?device_name=foreman-bot` in a browser
- On your phone: Signal -> Settings -> Linked Devices -> scan the QR code
- Remove the proxy: `incus config device remove my-signal-bot proxy8080`

**Option B: Register a new number** (needs a phone that can receive SMS/calls)

```bash
incus exec my-signal-bot -- signal-account-register +1234567890
# Follow the prompts for captcha if needed, then:
incus exec my-signal-bot -- signal-account-register --verify +1234567890 123456
```

### 4. Verify the account

```bash
incus exec my-signal-bot -- curl -s http://127.0.0.1:8080/v1/about | python3 -m json.tool
```

### 5. Stop the instance (foreman will start/stop it)

```bash
incus stop my-signal-bot
```

### 6. Configure foreman

Add to your foreman config:

```python
integrations = [
    {
        "type": "sandboxed",
        "profile": "my-profile",
        "container": "my-signal-bot",
        "phone_number": "+1234567890",
        "allowed_senders": ["+1111111111", "7670764e-7eb2-4028-8543-1d882ea2b034"],
        "allowed_group_ids": ["base64groupid1"],
    },
]
```

**Security**: `allowed_senders` and `allowed_group_ids` are **mandatory whitelists**.
The bot will silently ignore messages from any sender or group not in these lists.
`allowed_senders` accepts phone numbers (e.g. `"+1234567890"`) or Signal UUIDs
(e.g. `"7670764e-..."`) — contacts with private phone numbers are only identifiable by UUID.

**Optional settings** (apply to any sandboxed integration, not just Signal):

| Setting | Default | Description |
|---------|---------|-------------|
| `max_file_size` | `52428800` (50 MB) | Maximum size per file for attachment relay |
| `max_session_bytes` | `209715200` (200 MB) | Maximum total attachment bytes per session |

## Attachments

Files are supported bidirectionally:

- **Incoming** (user sends photo/document via Signal):
  The worker downloads the attachment from signal-cli-rest-api and saves it to `/tmp/foreman_uploads/` inside the container.
  The message content references the local path (e.g., `[photo.jpg](/tmp/foreman_uploads/abc123/photo.jpg)`).
  Foreman relays the file into the session container so the agent can read it.

- **Outgoing** (agent sends a file back):
  The agent writes a file under `/tmp/foreman_uploads/` and references it in its reply.
  Foreman relays the file into the worker container, and the worker sends it as a Signal attachment via signal-cli-rest-api's base64 attachment support.

Limits: 50 MB per file, 200 MB per session.

## Account Management

Use `signal-account-setup` inside the container for common account operations:

```bash
incus exec my-signal-bot -- signal-account-setup pin 12345         # Set registration lock PIN
incus exec my-signal-bot -- signal-account-setup username mybot.42  # Set username
incus exec my-signal-bot -- signal-account-setup profile "My Bot"   # Set display name
incus exec my-signal-bot -- signal-account-setup hide-number        # Hide phone number
incus exec my-signal-bot -- signal-account-setup info               # Show account info
```

Run `signal-account-setup` with no arguments for the full list of commands.

## Account Data Persistence

Signal account data (keys, sessions, contacts) is stored at `/var/lib/signal-cli` inside the container. This directory persists across container stop/start cycles since the container is not ephemeral (foreman uses `incus stop`/`incus start`, not delete).

### Rebuilding the container while keeping the account

If you need to rebuild from a newer template but keep the Signal account:

```bash
# 1. Back up the account state
incus file pull -r my-signal-bot/var/lib/signal-cli /tmp/signal-cli-backup

# 2. Rebuild the template
./build.sh --type container

# 3. Create a new instance
incus delete my-signal-bot
incus copy foreman-template-signal my-signal-bot

# 4. Restore the account state
incus start my-signal-bot
incus file push -r /tmp/signal-cli-backup/ my-signal-bot/var/lib/signal-cli
incus exec my-signal-bot -- systemctl restart signal-cli-rest-api
```

### Updating scripts without rebuilding

To push updated scripts to an existing container without rebuilding:

```bash
cd incus_templates/sandboxed_integrations/signal
for f in scripts/*; do
  incus file push --mode 0755 "$f" "my-signal-bot/opt/foreman-sandbox-worker/$f"
done
# Also update worker.py if needed:
incus file push worker.py my-signal-bot/opt/foreman-sandbox-worker/worker.py
```

## Troubleshooting

```bash
# Check service status
incus exec my-signal-bot -- systemctl status signal-cli-rest-api
incus exec my-signal-bot -- systemctl status foreman-sandbox-worker

# View logs
incus exec my-signal-bot -- journalctl -u signal-cli-rest-api -f
incus exec my-signal-bot -- journalctl -u foreman-sandbox-worker -f

# Test the REST API directly
incus exec my-signal-bot -- curl -s http://127.0.0.1:8080/v1/health
incus exec my-signal-bot -- curl -s http://127.0.0.1:8080/v1/about | python3 -m json.tool

# Send a test message
incus exec my-signal-bot -- curl -X POST -H "Content-Type: application/json" \
    -d '{"message": "Hello from foreman!", "number": "+1234567890", "recipients": ["+0987654321"]}' \
    http://127.0.0.1:8080/v2/send
```
