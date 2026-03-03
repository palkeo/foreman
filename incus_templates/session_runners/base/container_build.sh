#!/usr/bin/env bash
# Runs INSIDE the build container to set up the shared foreman base template.
#
# Installs all shared infrastructure: user, packages, uv, pip shim, pre-commit
# hook, Node.js.  Worker-specific scripts (anthropic/container_build.sh,
# opencode/container_build.sh) run on top of this base to add their tools.

set -euo pipefail

# When running behind a MITM proxy, tools that bundle their own TLS roots
# (uv/rustls, Node.js/npm) don't trust the proxy's CA certificate.
# Point them at the system cert store which includes the proxy CA.
if [[ -n "${HTTPS_PROXY:-}" ]]; then
    export NODE_EXTRA_CA_CERTS=/etc/ssl/certs/ca-certificates.crt
fi

echo "==> Creating user..."
useradd -m -u 1000 -s /bin/bash -G sudo user
echo 'user ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/user
# Preserve proxy env vars through sudo so that tools like apt-get, curl, etc.
# keep working when run as root. Foreman sets HTTP(S)_PROXY to route traffic
# through its MITM proxy allowlist, and sudo strips env vars by default.
echo 'Defaults env_keep += "http_proxy https_proxy HTTP_PROXY HTTPS_PROXY no_proxy NO_PROXY"' > /etc/sudoers.d/proxy

echo "==> Installing base packages..."
apt-get update -qq
apt-get install -y -qq \
    python3 python3-venv python-is-python3 \
    git curl ca-certificates gnupg sudo tree \
    build-essential rustup \
    ripgrep jq pre-commit

echo "==> Installing uv..."
curl -LsSf https://astral.sh/uv/install.sh | env INSTALLER_NO_MODIFY_PATH=1 sh
cp /root/.local/bin/uv /usr/local/bin/uv
cp /root/.local/bin/uvx /usr/local/bin/uvx

# When running behind a MITM proxy, uv's default rustls backend doesn't trust
# the proxy's CA certificate.  Use native TLS (OpenSSL) which reads the system
# cert store at /etc/ssl/certs/ca-certificates.crt.
UV_NATIVE_TLS_FLAG=()
if [[ -n "${HTTPS_PROXY:-}" ]]; then
    UV_NATIVE_TLS_FLAG=("--native-tls")
fi

echo "==> Installing ruff..."
uv pip install --system --break-system-packages "${UV_NATIVE_TLS_FLAG[@]}" ruff

echo "==> Installing foreman session helper scripts..."
for script in /tmp/foreman-helpers/foreman-*; do
    cp "$script" /usr/local/bin/
    chmod +x "/usr/local/bin/$(basename "$script")"
done

echo "==> Installing pip shim (redirects pip → uv pip)..."
cat > /usr/local/bin/pip << 'PIPEOF'
#!/bin/sh
echo "⚠️  pip is not installed. Your command was redirected to uv:" >&2
echo "   pip $* → uv pip $*" >&2
echo "   Please use 'uv' directly (e.g. 'uv add', 'uv run', 'uv pip')." >&2
echo "" >&2
exec /usr/local/bin/uv pip "$@"
PIPEOF
chmod +x /usr/local/bin/pip
ln -sf /usr/local/bin/pip /usr/local/bin/pip3

echo "==> Setting up global pre-commit hook..."
git config --system core.hooksPath /home/user/.config/git/hooks
mkdir -p /home/user/.config/git/hooks
cat > /home/user/.config/git/hooks/pre-commit << 'EOF'
#!/bin/sh
# Run pre-commit if the repo has a config file.
if [ -f .pre-commit-config.yaml ]; then
    exec pre-commit run --hook-stage pre-commit
fi
EOF
chmod +x /home/user/.config/git/hooks/pre-commit

echo "==> Installing Node.js 22..."
mkdir -p /etc/apt/keyrings
curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key \
    | gpg --dearmor -o /etc/apt/keyrings/nodesource.gpg
echo 'deb [signed-by=/etc/apt/keyrings/nodesource.gpg] https://deb.nodesource.com/node_22.x nodistro main' \
    > /etc/apt/sources.list.d/nodesource.list
apt-get update -qq
apt-get install -y -qq nodejs
rm -f /etc/apt/sources.list.d/nodesource.list /etc/apt/keyrings/nodesource.gpg

echo "==> Setting home directory permissions..."
chown -R user:user /home/user

echo "==> Cleaning up..."
apt-get clean

echo "==> Base container build complete."
