#!/usr/bin/env bash
# Runs INSIDE the build container to set up the Matrix integration worker.
#
# Installs:
#   - Python 3 + venv
#   - libolm (C library required for E2E encryption)
#   - matrix-nio[e2e] + markdown (in /opt/foreman-sandbox-worker/venv)
#   - systemd service for the foreman worker
#
# matrix-nio[e2e] provides full Olm/Megolm E2E encryption support.
# The libolm C library is a build/runtime dependency.
#
# Expects the following files to already be pushed into the container:
#   /opt/foreman-sandbox-worker/worker.py
#   /opt/foreman-sandbox-worker/systemd/foreman-sandbox-worker.service

set -euo pipefail

# ---------------------------------------------------------------------------
# Base packages + libolm
# ---------------------------------------------------------------------------

echo "==> Installing base packages and libolm..."
apt-get update -qq
apt-get install -y -qq \
    python3 python3-pip python3-venv python-is-python3 \
    ca-certificates curl \
    libolm-dev

# ---------------------------------------------------------------------------
# Unprivileged user for the worker service
# ---------------------------------------------------------------------------

echo "==> Creating sandbox user..."
useradd --system --shell /usr/sbin/nologin --home-dir /opt/foreman-sandbox-worker sandbox

# ---------------------------------------------------------------------------
# Python venv + matrix-nio[e2e]
# ---------------------------------------------------------------------------

echo "==> Setting up Python venv and matrix-nio[e2e]..."
python3 -m venv /opt/foreman-sandbox-worker/venv
/opt/foreman-sandbox-worker/venv/bin/pip install --quiet \
    'matrix-nio[e2e]>=0.24,<1.0' \
    'markdown>=3.5,<4.0' \
    'pytest>=7,<9'

# ---------------------------------------------------------------------------
# Persistent crypto store directory
# ---------------------------------------------------------------------------

echo "==> Creating crypto store directory..."
mkdir -p /opt/foreman-sandbox-worker/crypto_store

# ---------------------------------------------------------------------------
# systemd service
# ---------------------------------------------------------------------------

echo "==> Installing systemd service..."
chown -R sandbox:sandbox /opt/foreman-sandbox-worker
cp /opt/foreman-sandbox-worker/systemd/foreman-sandbox-worker.service \
    /etc/systemd/system/foreman-sandbox-worker.service

systemctl enable foreman-sandbox-worker

# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------

echo "==> Cleaning up..."
apt-get clean

echo "==> Container build complete."
