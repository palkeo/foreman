#!/usr/bin/env bash
# Build the foreman Matrix integration template.
#
# Creates an Incus instance that runs:
#   - A foreman sandbox worker that bridges Matrix <-> foreman sessions
#   - matrix-nio[e2e] for full E2E encryption support
#
# Creates: foreman-template-matrix  (stopped instance ready to be started)
# Based on: debian/trixie
#
# Prerequisites:
#   - incus installed and configured
#   - Network access for package downloads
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

TEMPLATE_NAME="foreman-template-matrix"
BUILD_NAME="foreman-build-matrix-tmp"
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
    "$SCRIPT_DIR/test_tables.py" \
    "$BUILD_NAME/opt/foreman-sandbox-worker/test_tables.py"
incus file push -p \
    "$SCRIPT_DIR/systemd/foreman-sandbox-worker.service" \
    "$BUILD_NAME/opt/foreman-sandbox-worker/systemd/foreman-sandbox-worker.service"
incus file push --mode 0755 \
    "$SCRIPT_DIR/container_build.sh" \
    "$BUILD_NAME/tmp/container_build.sh"

echo "==> Running build script inside $INSTANCE_TYPE (this takes a few minutes)..."
incus exec "$BUILD_NAME" -- /tmp/container_build.sh

echo "==> Verifying installation..."
incus exec "$BUILD_NAME" -- /opt/foreman-sandbox-worker/venv/bin/python3 \
    -c "import nio; print('matrix-nio OK')"
incus exec "$BUILD_NAME" -- /opt/foreman-sandbox-worker/venv/bin/python3 \
    -c "from nio.crypto import decrypt_attachment; print('E2E encryption support OK')"
incus exec "$BUILD_NAME" -- systemctl is-enabled foreman-sandbox-worker

echo "==> Running worker unit tests..."
incus exec "$BUILD_NAME" --cwd /opt/foreman-sandbox-worker -- \
    /opt/foreman-sandbox-worker/venv/bin/python3 -m pytest test_tables.py -v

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
echo "     incus copy $TEMPLATE_NAME my-matrix-bot"
echo ""
echo "  2. Add to foreman config:"
echo '     {"type": "sandboxed", "profile": "...", "container": "my-matrix-bot",'
echo '      "homeserver_url": "https://matrix.example.com",'
echo '      "user_id": "@bot:example.com",'
echo '      "password": "hunter2",'
echo '      "allowed_room_ids": ["!abc:example.com"]}'
echo ""
echo "  3. Start foreman — it will start/stop the container automatically."
