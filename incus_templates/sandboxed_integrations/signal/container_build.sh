#!/usr/bin/env bash
# Runs INSIDE the build container to set up the Signal integration worker.
#
# Installs:
#   - signal-cli (Java) + JRE 21
#   - signal-cli-rest-api (built from Go source)
#   - aiohttp (Python, for the foreman worker to talk to signal-cli-rest-api)
#   - systemd services for signal-cli-rest-api and the foreman worker
#   - helper scripts for Signal account setup
#
# Expects the following files to already be pushed into the container:
#   /opt/foreman-sandbox-worker/worker.py
#   /opt/foreman-sandbox-worker/systemd/foreman-sandbox-worker.service
#   /opt/foreman-sandbox-worker/systemd/signal-cli-rest-api.service
#   /opt/foreman-sandbox-worker/scripts/signal-account-link
#   /opt/foreman-sandbox-worker/scripts/signal-account-register

set -euo pipefail

SIGNAL_CLI_VERSION="0.13.24"
SIGNAL_CLI_REST_API_REPO="https://github.com/bbernhard/signal-cli-rest-api.git"
SIGNAL_CLI_REST_API_TAG="0.97"
SWAG_VERSION="1.16.4"

# ---------------------------------------------------------------------------
# Base packages
# ---------------------------------------------------------------------------

echo "==> Installing base packages..."
apt-get update -qq
apt-get install -y -qq \
    python3 python3-pip python3-venv python-is-python3 \
    ca-certificates curl wget git zip unzip \
    openjdk-21-jre-headless \
    golang-go

# ---------------------------------------------------------------------------
# signal-cli (Java)
# ---------------------------------------------------------------------------

echo "==> Installing signal-cli ${SIGNAL_CLI_VERSION}..."
# Use /var/tmp for build artifacts — /tmp may be a small tmpfs on VMs.
BUILD_DIR=/var/tmp/signal-build
mkdir -p "$BUILD_DIR"
cd "$BUILD_DIR"
wget -nv "https://github.com/AsamK/signal-cli/releases/download/v${SIGNAL_CLI_VERSION}/signal-cli-${SIGNAL_CLI_VERSION}.tar.gz" \
    -O signal-cli.tar.gz
tar xf signal-cli.tar.gz -C /opt
ln -sf "/opt/signal-cli-${SIGNAL_CLI_VERSION}/bin/signal-cli" /usr/local/bin/signal-cli
rm signal-cli.tar.gz

# Create a dedicated unprivileged user for the services.
useradd --system --shell /usr/sbin/nologin --home-dir /var/lib/signal-cli signal

# Create config directory for signal-cli
mkdir -p /var/lib/signal-cli
chown -R signal:signal /var/lib/signal-cli

# Verify
signal-cli --version

# ---------------------------------------------------------------------------
# signal-cli-rest-api (Go, built from source)
# ---------------------------------------------------------------------------

echo "==> Building signal-cli-rest-api..."
cd "$BUILD_DIR"
git clone --depth 1 --branch "${SIGNAL_CLI_REST_API_TAG}" "${SIGNAL_CLI_REST_API_REPO}" signal-cli-rest-api-src

# Install swag for Swagger doc generation (needed before Go build)
export GOPATH="$BUILD_DIR/go"
go install "github.com/swaggo/swag/cmd/swag@v${SWAG_VERSION}"

cd "$BUILD_DIR/signal-cli-rest-api-src/src"
"${GOPATH}/bin/swag" init
go build -o /usr/local/bin/signal-cli-rest-api main.go

# Clean up build artifacts (not needed at runtime)
cd /
rm -rf "$BUILD_DIR"

echo "==> signal-cli-rest-api built OK"

# ---------------------------------------------------------------------------
# Python venv + aiohttp (for the foreman worker)
# ---------------------------------------------------------------------------

echo "==> Setting up Python venv and aiohttp..."
python3 -m venv /opt/foreman-sandbox-worker/venv
/opt/foreman-sandbox-worker/venv/bin/pip install --quiet 'aiohttp>=3,<4' 'pytest>=7,<9'

# ---------------------------------------------------------------------------
# systemd services
# ---------------------------------------------------------------------------

# Ensure the signal user can read worker files and write to the venv cache.
chown -R signal:signal /opt/foreman-sandbox-worker

echo "==> Installing systemd services..."
cp /opt/foreman-sandbox-worker/systemd/signal-cli-rest-api.service \
    /etc/systemd/system/signal-cli-rest-api.service
cp /opt/foreman-sandbox-worker/systemd/foreman-sandbox-worker.service \
    /etc/systemd/system/foreman-sandbox-worker.service

systemctl enable signal-cli-rest-api
systemctl enable foreman-sandbox-worker

# ---------------------------------------------------------------------------
# Helper scripts
# ---------------------------------------------------------------------------

echo "==> Installing helper scripts..."
chmod +x /opt/foreman-sandbox-worker/scripts/*
ln -sf /opt/foreman-sandbox-worker/scripts/signal-account-link /usr/local/bin/signal-account-link
ln -sf /opt/foreman-sandbox-worker/scripts/signal-account-register /usr/local/bin/signal-account-register
ln -sf /opt/foreman-sandbox-worker/scripts/signal-account-setup /usr/local/bin/signal-account-setup

# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------

echo "==> Cleaning up..."
apt-get remove -y -qq golang-go
apt-get autoremove -y -qq
apt-get clean

echo "==> Container build complete."
