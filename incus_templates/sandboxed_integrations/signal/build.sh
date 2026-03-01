#!/usr/bin/env bash
# Build the foreman Signal integration template.
#
# Creates an Incus instance that runs:
#   - signal-cli + signal-cli-rest-api (on localhost:8080)
#   - A foreman sandbox worker that bridges Signal <-> foreman sessions
#
# Creates: foreman-template-signal  (stopped instance ready to be started)
# Based on: debian/trixie
#
# Prerequisites:
#   - incus installed and configured
#   - Network access for package downloads
#
# After building the template, you need to set up a Signal account.
# See the README or run the helper scripts inside the container:
#   incus exec <instance> -- signal-account-link
#   incus exec <instance> -- signal-account-register +1234567890
#
# Usage: ./build.sh --type <container|vm>

set -euo pipefail

# -- Parse arguments ----------------------------------------------------------

usage() {
    echo "Usage: $0 --type <container|vm>"
    echo ""
    echo "Options:"
    echo "  --type    Instance type: 'container' or 'vm' (required)"
    exit 1
}

INSTANCE_TYPE=""

while [[ $# -gt 0 ]]; do
    case "$1" in
        --type)
            if [[ $# -lt 2 ]]; then
                echo "Error: --type requires an argument."
                usage
            fi
            INSTANCE_TYPE="$2"
            shift 2
            ;;
        -h|--help)
            usage
            ;;
        *)
            echo "Error: unknown argument '$1'"
            usage
            ;;
    esac
done

if [[ -z "$INSTANCE_TYPE" ]]; then
    echo "Error: --type is required."
    usage
fi

if [[ "$INSTANCE_TYPE" != "container" && "$INSTANCE_TYPE" != "vm" ]]; then
    echo "Error: --type must be 'container' or 'vm', got '$INSTANCE_TYPE'."
    exit 1
fi

INIT_FLAGS=()
if [[ "$INSTANCE_TYPE" == "vm" ]]; then
    INIT_FLAGS+=("--vm" "-c" "limits.memory=2GiB" "-c" "limits.cpu=2")
fi

TEMPLATE_NAME="foreman-template-signal"
BUILD_NAME="foreman-build-signal-tmp"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

# -- Build --------------------------------------------------------------------

echo "==> Removing stale build instance (if any)..."
incus delete --force "$BUILD_NAME" 2>/dev/null || true

echo "==> Creating build $INSTANCE_TYPE from debian/trixie..."
incus init images:debian/trixie "$BUILD_NAME" "${INIT_FLAGS[@]}"

echo "==> Starting $INSTANCE_TYPE..."
incus start "$BUILD_NAME"

echo "==> Waiting for agent..."
for i in $(seq 1 60); do
    incus exec "$BUILD_NAME" -- true 2>/dev/null && break
    sleep 1
done

echo "==> Waiting for networking..."
incus exec "$BUILD_NAME" -- bash -c 'for i in $(seq 1 30); do ping -c1 -W1 deb.debian.org &>/dev/null && break; sleep 1; done'

echo "==> Pushing files into $INSTANCE_TYPE..."
incus file push -p \
    "$SCRIPT_DIR/worker.py" \
    "$BUILD_NAME/opt/foreman-sandbox-worker/worker.py"
incus file push -p \
    "$SCRIPT_DIR/signal_format.py" \
    "$BUILD_NAME/opt/foreman-sandbox-worker/signal_format.py"
incus file push -p \
    "$SCRIPT_DIR/test_signal_format.py" \
    "$BUILD_NAME/opt/foreman-sandbox-worker/test_signal_format.py"
incus file push -p \
    "$SCRIPT_DIR/systemd/foreman-sandbox-worker.service" \
    "$BUILD_NAME/opt/foreman-sandbox-worker/systemd/foreman-sandbox-worker.service"
incus file push -p \
    "$SCRIPT_DIR/systemd/signal-cli-rest-api.service" \
    "$BUILD_NAME/opt/foreman-sandbox-worker/systemd/signal-cli-rest-api.service"
incus file push -p --mode 0755 \
    "$SCRIPT_DIR/scripts/signal-account-link" \
    "$BUILD_NAME/opt/foreman-sandbox-worker/scripts/signal-account-link"
incus file push -p --mode 0755 \
    "$SCRIPT_DIR/scripts/signal-account-register" \
    "$BUILD_NAME/opt/foreman-sandbox-worker/scripts/signal-account-register"
incus file push -p --mode 0755 \
    "$SCRIPT_DIR/scripts/signal-account-setup" \
    "$BUILD_NAME/opt/foreman-sandbox-worker/scripts/signal-account-setup"
incus file push --mode 0755 \
    "$SCRIPT_DIR/container_build.sh" \
    "$BUILD_NAME/tmp/container_build.sh"

echo "==> Running build script inside $INSTANCE_TYPE (this takes a few minutes)..."
incus exec "$BUILD_NAME" -- /tmp/container_build.sh

echo "==> Verifying installation..."
incus exec "$BUILD_NAME" -- signal-cli --version
incus exec "$BUILD_NAME" -- signal-cli-rest-api --help 2>&1 | head -1 || true
incus exec "$BUILD_NAME" -- /opt/foreman-sandbox-worker/venv/bin/python3 \
    -c "import aiohttp; print(f'aiohttp {aiohttp.__version__} OK')"
incus exec "$BUILD_NAME" -- systemctl is-enabled signal-cli-rest-api
incus exec "$BUILD_NAME" -- systemctl is-enabled foreman-sandbox-worker
incus exec "$BUILD_NAME" -- which signal-account-link
incus exec "$BUILD_NAME" -- which signal-account-register

echo "==> Running worker unit tests..."
incus exec "$BUILD_NAME" --cwd /opt/foreman-sandbox-worker -- \
    /opt/foreman-sandbox-worker/venv/bin/python3 -m pytest test_signal_format.py -v

echo "==> Stopping build $INSTANCE_TYPE..."
incus stop "$BUILD_NAME"

echo "==> Removing old template (if any)..."
incus delete "$TEMPLATE_NAME" 2>/dev/null || true

echo "==> Creating template from build $INSTANCE_TYPE..."
incus copy "$BUILD_NAME" "$TEMPLATE_NAME"

echo "==> Cleaning up build $INSTANCE_TYPE..."
incus delete "$BUILD_NAME"

echo ""
echo "============================================================"
echo "  Template '$TEMPLATE_NAME' ($INSTANCE_TYPE) is ready!"
echo "============================================================"
echo ""
echo "Next steps:"
echo ""
echo "  1. Create an instance from the template:"
echo "     incus copy $TEMPLATE_NAME my-signal-bot"
echo ""
echo "  2. Start it and set up a Signal account:"
echo "     incus start my-signal-bot"
echo "     incus exec my-signal-bot -- signal-account-link"
echo "     # or: incus exec my-signal-bot -- signal-account-register +1234567890"
echo ""
echo "  3. Stop it (foreman will start/stop it):"
echo "     incus stop my-signal-bot"
echo ""
echo "  4. Add to foreman config:"
echo '     {"type": "sandboxed", "profile": "...", "container": "my-signal-bot",'
echo '      "phone_number": "+1234567890",'
echo '      "allowed_senders": ["+1111111111"],'
echo '      "allowed_group_ids": ["base64groupid"]}'
