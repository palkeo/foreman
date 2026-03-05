# Matrix Integration (Sandboxed)

Bridges Matrix (Element) rooms to foreman sessions, with full **E2E encryption**
support via `matrix-nio[e2e]`.

## Architecture

```
Matrix Homeserver  <--HTTPS-->  [ Incus Container ]  <--TCP/JSON-lines-->  Foreman
                                  matrix-nio[e2e]                           |
                                  worker.py                           Session containers
                                  crypto_store/                        (ephemeral)
```

The worker runs inside a persistent Incus container. It:
- Connects to the Matrix homeserver using matrix-nio with E2E encryption
- Listens for messages in joined rooms (detects @-mentions)
- Bridges messages to foreman via the sandbox JSON-lines protocol
- Relays agent responses (text + files) back to Matrix rooms
- Fetches room message history for context

## Quick Start

### 1. Create a Matrix bot account

Create a dedicated Matrix account for the bot on your homeserver (e.g., via
Element or the Synapse admin API). Note the:
- **Homeserver URL** (e.g., `https://matrix.example.com`)
- **User ID** (e.g., `@foreman-bot:example.com`)
- **Password** (for initial login — the worker generates its own device)

### 2. Build the template

```bash
cd incus_templates/sandboxed_integrations/matrix/
./build.sh --type container    # or --type vm
```

This creates `foreman-template-matrix`.

### 3. Create an instance

```bash
incus copy foreman-template-matrix my-matrix-bot
```

### 4. Configure foreman

Add to your foreman config's `integrations` list:

```python
{
    "type": "sandboxed",
    "profile": "green",
    "container": "my-matrix-bot",
    "homeserver_url": "https://matrix.example.com",
    "user_id": "@foreman-bot:example.com",
    "password": "your-bot-password",
    # Optional: restrict to specific rooms (empty = all joined rooms)
    "allowed_room_ids": ["!roomid1:example.com", "!roomid2:example.com"],
}
```

#### Authentication options

**Password login** (recommended for first setup — generates a new device):
```python
"password": "your-bot-password",
```

**Access token** (for reusing an existing device):
```python
"access_token": "syt_...",
"device_id": "ABCDEF1234",
```

### 5. Start foreman

Foreman will start the container automatically and the worker will:
1. Log in to Matrix (creating a new E2E device if using password)
2. Perform an initial sync
3. Start listening for messages

## E2E Encryption

The worker uses `matrix-nio[e2e]` with a **persistent crypto store** at
`/opt/foreman-sandbox-worker/crypto_store/` inside the container. This store
survives container stop/start cycles and holds:

- Olm account keys (device identity)
- Megolm session keys (room encryption)
- Device trust state

### Key behaviors

- **Auto-join**: The bot auto-joins rooms it's invited to
- **Trust on first use**: The bot sends to all devices regardless of
  verification state (`ignore_unverified_devices=True`)
- **Key persistence**: The crypto store persists across restarts, so the bot
  doesn't lose access to encrypted room history
- **Encrypted attachments**: Media in encrypted rooms is automatically
  decrypted on download and encrypted on upload

### If E2E breaks

If the bot can't decrypt messages (common after long downtime or store
corruption):

1. Stop the container: `incus stop my-matrix-bot`
2. Delete the crypto store: `incus exec my-matrix-bot -- rm -rf /opt/foreman-sandbox-worker/crypto_store/`
3. Restart — the worker will create a new device and re-establish sessions

Note: this creates a new device, so existing room members may see "unverified
device" warnings until they accept it.

## Mention Detection

The bot responds to messages that mention it via:
- Full user ID: `@foreman-bot:example.com`
- Localpart: `@foreman-bot` or `foreman-bot`
- Display name: whatever the bot's profile display name is
- HTML mention link: `<a href="https://matrix.to/#/@foreman-bot:example.com">...</a>`

A mention starts a new session. Once a session is active, all messages in the
room are forwarded to the agent (no further mentions needed). When the session
ends, the next mention creates a new one.

## Attachments

**Incoming** (user -> bot): Media attachments are downloaded to
`/tmp/foreman_uploads/<unique_id>/filename` inside the worker container,
then relayed to the session container by foreman. The agent sees them as
local file paths in the message content.

**Outgoing** (bot -> user): The agent writes files under
`/tmp/foreman_uploads/` and references them in markdown. Foreman relays them
to the worker container, which uploads them to Matrix.

## Session Keying

Sessions are keyed by `("matrix", room_id)`. Each room gets one session at a
time. When a session ends (timeout, completion), the next mention in that room
creates a new session.

## Troubleshooting

### Check worker logs
```bash
incus exec my-matrix-bot -- journalctl -u foreman-sandbox-worker -f
```

### Test Matrix connectivity
```bash
incus exec my-matrix-bot -- /opt/foreman-sandbox-worker/venv/bin/python3 -c "
import asyncio
from nio import AsyncClient
async def test():
    c = AsyncClient('https://matrix.example.com', '@bot:example.com')
    r = await c.login('password')
    print(r)
    await c.close()
asyncio.run(test())
"
```

### Verify E2E support
```bash
incus exec my-matrix-bot -- /opt/foreman-sandbox-worker/venv/bin/python3 -c "
from nio.crypto import decrypt_attachment
print('E2E encryption support is available')
"
```

### Check crypto store
```bash
incus exec my-matrix-bot -- ls -la /opt/foreman-sandbox-worker/crypto_store/
```
