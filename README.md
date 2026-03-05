# Foreman

A secure orchestrator for running short-lived interactive LLM sessions in sandboxed Incus containers. It is designed to be self-hosted.

Read the [blog post](https://www.palkeo.com/en/blog/foreman.html) for a high-level overview of what this project is.

## What it does

 - **Sandboxes agents** in ephemeral Incus containers or VMs with full root access: agents can do anything inside.
 - **Intercepts all network traffic** through a MITM proxy that controls access per domain, path, and HTTP method. The proxy strips headers to minimize side-channels.
 - **Injects secrets transparently**: agents never see API keys or tokens. The proxy adds real credentials to outgoing requests, so even a compromised agent can't exfiltrate them.
 - **Connects to chat platforms and forges** (Telegram, Signal, web UI, Forgejo...) so you can talk to agents from your phone and run many in parallel.
 - **Logs everything**: all LLM thoughts, tool calls, and network activity are persisted as structured session logs, and can be made available to future agents for introspection and self-improvement.

## What it does not do

 - Implement its own agent loop: it runs Claude Code, OpenCode, or whatever you want inside containers.
 - Reinvent sandboxing: Incus handles the containers/VMs. Foreman handles orchestration, networking, and secrets.

## How it works

### Sessions & Lifecycle

Sessions are ephemeral instances (container or VMs). Each session has an associated name (`default-web-84`) and ephemeral secret. The secret is used to authenticate to Foreman.

Each session runs in an ephemeral Incus instance, and is started by an integration, generally when a bot is pinged.

The instance starts, and it runs the `foreman-phonehome` service, that will read the ephemeral secret and phone back to Foreman, establishing a communication channel.
It is sent an initial system prompt + the first user message.
The integration watches the thread and forwards any subsequent user message.

The agent is free to do anything in the container.

The container gets destroyed after a configured runtime.
The agent gets notified before this happens so as to minimize the chance of losing important work.

### Profiles

A profile is configuration to define agent setup: what container template to use, what capabilities to allow, whether to give internet access, etc.

In the configuration, you list the integrations, and the profile configures what capabilities will be initialized when the integration starts a new session.

### MITM Proxy

The MITM proxy lives in the `proxy` module of Foreman.

It creates a root CA that's injected into the agent machines. When the profile has `internet=False`, all traffic must go through the MITM proxy, and anything not matching a rule is blocked (including DNS queries).

You can then define `rules` to granularly allow specific URLs.

### Integrations

Integrations connect to chat platforms, and act as a bridge between the agent and the chat platform.

They will implement glue to handle file transfer, define rules to start a new session, etc.

We have a generic `sandboxed` integration, that lets you run the integration in a sandboxed Incus instance, so that you don't run untrusted code with root access on your host machine.

### Capabilities

Capabilities can hook in the core of Foreman, generally in:
 - session start/end: allows for injecting env vars, mounting directories, pushing files, etc.
 - the MITM proxy: they can hook into specific URLs, and run custom code to inject credentials & parse the communication to do advanced logging.

When an agent needs to call an external LLM endpoint, that's also implemented as a capability: the API key will be injected by it and it will log all agent thoughts and tool calls.

## Security

### What sessions have access to

Each session only ever has access to a session secret: it will NOT see any API key or other credentials.

That means that a container with internet access can only leak this ephemeral session secret: not very useful.

If an agent wants to exfiltrate private data it will necessarily need to fetch it through a capability. And all the capability usage is logged in the session logs, there is no way around it.

### Threat model

We recommend using different profiles, for example:
 - open: which has internet access but no access to sensitive data.
 - restricted: which has no internet access, but can read sensitive data (only read).

You only have to pick the correct profile when initiating a new session. In case of prompt injections:
 - the open profile can exfiltrate data, but the private data it accessed is logged, and it has no access to sensitive data.
 - the restricted profile cannot exfiltrate any data. It can only post it through the integration, or a capability it has access to.

### Known issues

By design, Foreman has root access on the host, it's needed to run containers.

The risk of side-channels for restricted profiles will always exist in some form. You can probably exfiltrate bits by cloning a github repo and counting the number of `clones` it had.

You need to make sure that the `restricted` profile cannot send data to the `open` profile: if this is possible, it opens a theoretical exfiltration path.

## Installation

### System Setup

Tests (and the bot itself) need a working Incus installation with a template container.

Foreman needs to run as root, or as a user with passwordless `sudo` access for `nft` and `incus` (it uses `sudo nft` to insert DNS drop rules for profiles without internet access).

```bash
# Install Incus (Arch)
sudo pacman -S incus
sudo systemctl enable --now incus.socket incus.service
sudo usermod -aG incus-admin $USER
sudo incus admin init --minimal

# Set up subuid/subgid for root (needed for Incus container idmap)
sudo usermod --add-subuids 1000000-1000000000 --add-subgids 1000000-1000000000 root
sudo systemctl restart incus.service incus.socket

# You need to re-login.

# Build the base template first (specify --type container or --type vm)
./incus_templates/session_runners/base/build.sh --type container
# Then build the worker template (auto-detects type from base)
./incus_templates/session_runners/anthropic/build.sh
```

#### Incus Hardening

Foreman automatically applies [Bridged NIC security](https://linuxcontainers.org/incus/docs/main/explanation/security/#bridged-nic-security) filters (MAC, IPv4, and IPv6 filtering) to every container before start, preventing address spoofing on the bridge.

### Configuration

See the `config/` directory for example configuration files.

We recommend that you configure a single profile with the anthropic session runner (you will need an API key), and configure the web interface. And then you should ask agents about the codebase and what you want to do next.

With the default config, to get started you will need to create a `~/.config/foreman/secrets.toml` file, with:

```toml
anthropic_api_key = "your-api-key"
web_server = "your-password"
```

### Running

```bash
foreman                        # start all configured integrations
foreman -v DEBUG               # verbose logging
```

### Dashboard

A standalone, read-only web dashboard for monitoring all active and recent sessions at a glance. It reads the JSONL session logs directly — no changes to Foreman itself are needed.

```bash
uv run foreman-dashboard
```

It shows which sessions are waiting for your input, which are actively working (with live tool-call feeds), and which have completed. Also surfaces merge request links, per-session costs, and user/status filters.

Zero external dependencies. Stdlib Python backend, vanilla HTML/CSS/JS frontend. See [`src/foreman/dashboard/README.md`](src/foreman/dashboard/README.md) for configuration, API docs, and development instructions.

### Testing

Unit tests:

```bash
uv run pytest tests/
```

Integration tests run real agents in Incus containers. See [`integration_tests/README.md`](integration_tests/README.md) for setup instructions.
