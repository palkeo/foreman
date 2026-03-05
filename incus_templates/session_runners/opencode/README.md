# opencode container template

Container template for running an [opencode](https://opencode.ai/) agent
inside a foreman-managed incus container.

## Architecture

```
foreman (host)  ←TCP→  phonehome.py (container)  ←HTTP→  opencode serve  ←HTTP→  LLM gateway
```

- **phonehome.py** — bridge between foreman's TCP protocol and the opencode
  HTTP API.  Handles auth, config, message forwarding, and SSE event streaming.
- **opencode serve** — headless opencode server providing an agentic coding
  loop with built-in tools (bash, file read/write/edit, etc.), backed by any
  OpenAI-compatible LLM provider via a LiteLLM gateway.
- **container_build.sh** — runs inside the container during image creation;
  installs opencode, Node.js, Python deps, and configures systemd.

## Testing phonehome.py locally

The integration test (`test_phonehome.py`) validates the full round-trip
**without** a real LLM.  It starts:

1. A **mock LLM backend** — HTTP server returning canned OpenAI
   chat-completion responses.
2. A **mock foreman** — TCP server driving the phonehome auth/config protocol.
3. The **real opencode server** (`opencode serve`).
4. The **phonehome bridge** (`phonehome.py`), connecting them together.

### Prerequisites

```bash
# Install opencode (v1.1+)
curl -fsSL https://opencode.ai/install | bash

# Install Python deps
uv pip install httpx httpx-sse
```

### Run

```bash
cd incus_templates/session_runners/opencode
python test_phonehome.py       # normal
python test_phonehome.py -v    # verbose
```

The test takes ~10 seconds and exits 0 on success.

## Debugging a live session

To attach to a running opencode session inside a container, first get
the session ID from the phonehome journal:

```bash
incus exec foreman-test-web-73 -- journalctl -feu foreman-phonehome
```

Look for the `Created opencode session: ses_...` line, then attach:

```bash
incus exec foreman-test-web-73 -- opencode attach http://localhost:4096 -s ses_3a8eae048ffeNcMSjhkv6hCj4p
```

Replace the container name and session ID as appropriate.
