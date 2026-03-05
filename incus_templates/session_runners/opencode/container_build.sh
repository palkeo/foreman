#!/usr/bin/env bash
# Runs INSIDE the container (on top of foreman-template-base) to install
# OpenCode-specific tools: opencode CLI and httpx for the phonehome bridge.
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

echo "==> Installing Open Code..."
npm install -g opencode-ai

echo "==> Setting up Python venv with httpx..."
# --native-tls when behind a MITM proxy so uv trusts the proxy's CA cert.
UV_NATIVE_TLS_FLAG=()
if [[ -n "${HTTPS_PROXY:-}" ]]; then
    UV_NATIVE_TLS_FLAG=("--native-tls")
fi
uv venv "${UV_NATIVE_TLS_FLAG[@]}" /opt/foreman-container-service/venv
uv pip install --python /opt/foreman-container-service/venv/bin/python "${UV_NATIVE_TLS_FLAG[@]}" httpx httpx-sse

echo "==> Installing systemd service..."
cp /opt/foreman-container-service/systemd/foreman-phonehome.service \
    /etc/systemd/system/foreman-phonehome.service
systemctl enable foreman-phonehome

echo "==> Worker build complete (opencode)."
