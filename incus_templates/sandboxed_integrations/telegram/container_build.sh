#!/usr/bin/env bash
# Runs INSIDE the build container to set up the Telegram integration worker.
#
# Installs:
#   - Python 3 + venv
#   - python-telegram-bot (in /opt/foreman-sandbox-worker/venv)
#   - systemd service for the foreman worker
#
# Much simpler than the Signal integration: no Java, no Go, no sidecar
# service.  python-telegram-bot talks directly to the Telegram Bot API
# over HTTPS.
#
# Expects the following files to already be pushed into the container:
#   /opt/foreman-sandbox-worker/worker.py
#   /opt/foreman-sandbox-worker/systemd/foreman-sandbox-worker.service

set -euo pipefail

# ---------------------------------------------------------------------------
# Base packages
# ---------------------------------------------------------------------------

echo "==> Installing base packages..."
apt-get update -qq
apt-get install -y -qq \
    python3 python3-pip python3-venv python-is-python3 \
    ca-certificates curl

# ---------------------------------------------------------------------------
# Unprivileged user for the worker service
# ---------------------------------------------------------------------------

echo "==> Creating sandbox user..."
useradd --system --shell /usr/sbin/nologin --home-dir /opt/foreman-sandbox-worker sandbox

# ---------------------------------------------------------------------------
# Python venv + python-telegram-bot
# ---------------------------------------------------------------------------

echo "==> Setting up Python venv and python-telegram-bot..."
python3 -m venv /opt/foreman-sandbox-worker/venv
/opt/foreman-sandbox-worker/venv/bin/pip install --quiet 'python-telegram-bot>=20,<22'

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
