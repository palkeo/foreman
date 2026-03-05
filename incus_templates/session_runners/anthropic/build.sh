#!/usr/bin/env bash
# Build the foreman Anthropic template on top of the shared base.
#
# Requires foreman-template-base to already exist (built by base/build.sh).
# Installs Claude Code, claude-agent-sdk, and the phonehome service.
#
# Creates: foreman-template-anthropic  (stopped instance ready to be copied)
# Based on: foreman-template-base
#
# Prerequisites:
#   - incus installed and configured
#   - foreman-template-base built (run base/build.sh first)
#   - Network access for package downloads
#
# Usage: ./build.sh

set -euo pipefail

BASE_TEMPLATE="foreman-template-base"
TEMPLATE_NAME="foreman-template-anthropic"
BUILD_NAME="foreman-build-anthropic-tmp"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

# Forward proxy settings into the container (same pattern as base/build.sh).
EXEC_ENV_FLAGS=()
if [[ -n "${HTTP_PROXY:-}" ]]; then
    EXEC_ENV_FLAGS+=("--env" "HTTP_PROXY=$HTTP_PROXY" "--env" "http_proxy=$HTTP_PROXY")
fi
if [[ -n "${HTTPS_PROXY:-}" ]]; then
    EXEC_ENV_FLAGS+=("--env" "HTTPS_PROXY=$HTTPS_PROXY" "--env" "https_proxy=$HTTPS_PROXY")
fi

# Verify base template exists.
if ! incus info "$BASE_TEMPLATE" &>/dev/null; then
    echo "Error: base template '$BASE_TEMPLATE' not found."
    echo "Run base/build.sh first."
    exit 1
fi

# -- Build --------------------------------------------------------------------

echo "==> Removing stale build instance (if any)..."
incus delete --force "$BUILD_NAME" 2>/dev/null || true

echo "==> Creating build instance from base template..."
incus copy "$BASE_TEMPLATE" "$BUILD_NAME"

echo "==> Starting instance..."
incus start "$BUILD_NAME"

echo "==> Waiting for agent..."
for i in $(seq 1 60); do
    incus exec "$BUILD_NAME" -- true 2>/dev/null && break
    sleep 1
done

echo "==> Waiting for networking..."
incus exec "$BUILD_NAME" "${EXEC_ENV_FLAGS[@]}" -- bash -c \
    'for i in $(seq 1 30); do apt-get update -qq 2>/dev/null && break; sleep 1; done'

echo "==> Pushing files into instance..."
incus file push -p \
    "$SCRIPT_DIR/phonehome.py" \
    "$BUILD_NAME/opt/foreman-container-service/phonehome.py"
incus file push -p \
    "$SCRIPT_DIR/systemd/foreman-phonehome.service" \
    "$BUILD_NAME/opt/foreman-container-service/systemd/foreman-phonehome.service"
incus file push --mode 0755 \
    "$SCRIPT_DIR/container_build.sh" \
    "$BUILD_NAME/tmp/container_build.sh"

echo "==> Running worker build script inside instance..."
incus exec "$BUILD_NAME" "${EXEC_ENV_FLAGS[@]}" -- /tmp/container_build.sh

echo "==> Verifying installation..."
incus exec "$BUILD_NAME" -- node --version
incus exec "$BUILD_NAME" -- claude --version
incus exec "$BUILD_NAME" -- /opt/foreman-container-service/venv/bin/python3 \
    -c "import claude_agent_sdk; print('claude-agent-sdk OK')"
incus exec "$BUILD_NAME" -- systemctl is-enabled foreman-phonehome

echo "==> Stopping build instance..."
incus stop "$BUILD_NAME"

echo "==> Removing old template (if any)..."
incus delete "$TEMPLATE_NAME" 2>/dev/null || true

echo "==> Creating template from build instance..."
incus copy "$BUILD_NAME" "$TEMPLATE_NAME"

echo "==> Cleaning up build instance..."
incus delete "$BUILD_NAME"

echo "==> Done! Template '$TEMPLATE_NAME' is ready."
