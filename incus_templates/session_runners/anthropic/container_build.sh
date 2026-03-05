#!/usr/bin/env bash
# Runs INSIDE the container (on top of foreman-template-base) to install
# Anthropic-specific tools: Claude Code and the Claude Agent SDK.
#
# Expects foreman-template-base to be fully set up (user, packages, uv,
# Node.js, Nix, etc.).
#
# Expects the following files to already be pushed into the container:
#   /opt/foreman-container-service/phonehome.py
#   /opt/foreman-container-service/systemd/foreman-phonehome.service

set -euo pipefail

# When running behind a MITM proxy, Node.js/npm don't trust the proxy's CA.
if [[ -n "${HTTPS_PROXY:-}" ]]; then
    export NODE_EXTRA_CA_CERTS=/etc/ssl/certs/ca-certificates.crt
fi

echo "==> Installing Claude Code..."
npm install -g @anthropic-ai/claude-code

echo "==> Setting up Python venv and claude-agent-sdk..."
# --native-tls when behind a MITM proxy so uv trusts the proxy's CA cert.
UV_NATIVE_TLS_FLAG=()
if [[ -n "${HTTPS_PROXY:-}" ]]; then
    UV_NATIVE_TLS_FLAG=("--native-tls")
fi
uv venv "${UV_NATIVE_TLS_FLAG[@]}" /opt/foreman-container-service/venv
uv pip install --python /opt/foreman-container-service/venv/bin/python "${UV_NATIVE_TLS_FLAG[@]}" claude-agent-sdk

echo "==> Ensuring there is a .claude directory with correct perms (so we can mount skill inside, and it won't be created as root)..."
mkdir -p /home/user/.claude
chown -R user:user /home/user/.claude

echo "==> Installing systemd service..."
cp /opt/foreman-container-service/systemd/foreman-phonehome.service \
    /etc/systemd/system/foreman-phonehome.service
systemctl enable foreman-phonehome

echo "==> Worker build complete (anthropic)."
