# Integration Tests

Integration tests run real Claude Code agents inside Incus containers.
They verify end-to-end behaviour: container lifecycle, network isolation,
proxy capabilities, and agent interactions with external services.

## Quick Start

### Prerequisites

1. **Incus** installed, with your user in the `incus-admin` group:
   ```bash
   sudo usermod -a -G incus-admin $USER
   # Log out and back in, or use `sg incus-admin -c "..."`
   ```

2. **Template containers** built (`foreman-template-base` and
   `foreman-template-anthropic`).  See `incus_templates/` for build
   scripts.

3. **`br_netfilter` kernel module** loaded (required by the NIC
   hardening tests):
   ```bash
   sudo modprobe br_netfilter
   ```

4. **Secrets file** at `~/.config/foreman/secrets.toml` with at least
   an Anthropic API key:
   ```toml
   anthropic_api_key = "sk-ant-..."
   ```
   The example `config/profiles.py` references `secrets["anthropic_api_key"]`.
   Any other keys referenced by your `config/integrations.py` (e.g.
   `web_server`) must also be present, even as dummy values.

5. **Config profiles** must be consistent — every profile name
   referenced in `config/integrations.py` must exist in
   `config/profiles.py`.

### Running

```bash
pytest integration_tests/ -v --log-cli-level=INFO
```

## Running Inside a Foreman Session (Foreman-in-Foreman)

Integration tests can run inside a foreman VM itself. This is useful when
you don't want to set up Incus on your host, or when a foreman agent needs
to run the tests as part of a task.

### How It Works

The inner foreman (running inside the VM) creates its own Incus containers
and proxies API requests through the outer foreman's proxy endpoints,
using the session secret for authentication:

```
inner container  ──►  inner foreman  ──►  outer foreman  ──►  upstream
                      (in the VM)         (on the host)       (api.anthropic.com, ...)
```

### Setup

Run the setup script, passing the outer foreman's gateway IP and your
session secret:

```bash
# The gateway IP is typically the bridge IP visible from the VM.
# The session secret is in $SECRET.
./integration_tests/setup_test_env.sh <gateway_ip:port> <session_secret>

# Example:
./integration_tests/setup_test_env.sh 10.13.117.1:8080 "$SECRET"
```

The script will:
1. Install Incus and initialise it
2. Load the `br_netfilter` kernel module (needed for NIC hardening tests)
3. Build the `foreman-template-base` and `foreman-template-anthropic` template containers
4. Overwrite `config/__init__.py` with a test config pointing upstream at the outer foreman
5. Add your user to the `incus-admin` group

After the script completes, run the tests:

```bash
# Use sg to pick up the new group without re-login
sg incus-admin -c ".venv/bin/pytest integration_tests/ -v --log-cli-level=INFO"
```

### Config Directory

Tests load configuration via `load_config()` which defaults to the repo's
`config/` directory.

**On the host**, the production `config/` directory is used directly. It
contains `profiles.py`, `integrations.py`, `_secrets.py` (which loads
secrets from `~/.config/foreman/secrets.toml`), and `rulesets.py`.

**In foreman-in-foreman**, the setup script overwrites `config/__init__.py`
with a self-contained test config (no imports of sub-modules like
`_secrets.py` or `profiles.py` — all values are inlined).  This is safe
because the VM's repo clone is ephemeral:

```python
profiles = {
    "test": {
        "name": "foreman-test",
        "persona": "You are Foreman Test, an AI assistant.",
        "template": "foreman-template-anthropic",
        "internet": True,
        "max_runtime": 120,
        "capabilities": {
            "anthropic": {
                "type": "anthropic",
                "api_key": "<session-secret>",
                "upstream_url": "https://api.anthropic.com",
            },
        },
    },
}

integrations = []
```

Key points:
- All `api_key` and `token` fields are set to the outer session secret
- Real service URLs are used; the outer foreman's MITM proxy injects credentials
- `integrations` is empty (tests create sessions programmatically via `fake_integration`)
- Capabilities use the standard `{"type": "...", ...}` format

### Troubleshooting

**Permission denied on Incus socket:**
Add your user to `incus-admin` and use `sg`:
```bash
sudo usermod -a -G incus-admin $USER
sg incus-admin -c "incus list"
```

**Permission denied on log files:**
Previous runs as root may have created log files owned by root:
```bash
sudo chown -R $USER:$USER ~/.local/share/foreman/logs/
```

**NIC hardening tests fail with `br_netfilter` error:**
```bash
sudo modprobe br_netfilter
```

**Template build fails:**
Make sure the VM has network access and enough disk space (~10 GB free).
The template build downloads packages and compiles dependencies.
