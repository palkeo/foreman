#!/usr/bin/env bash
# Build the shared foreman base template.
#
# Installs all shared infrastructure (user, packages, uv, Node.js, etc.)
# into a fresh Debian instance.  Worker-specific build scripts
# (anthropic/build.sh, opencode/build.sh) layer on top of this base.
#
# Creates: foreman-template-base  (stopped instance ready to be copied)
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
    HOST_CPUS=$(nproc)
    HOST_MEM_MIB=$(awk '/MemTotal/ {printf "%d", $2 / 1024}' /proc/meminfo)
    VM_MEM_MIB=$(( HOST_MEM_MIB / 4 ))
    # Ensure at least 4096 MiB (4 GiB) per VM
    if (( VM_MEM_MIB < 4096 )); then VM_MEM_MIB=4096; fi
    echo "==> VM memory limit: ${VM_MEM_MIB} MiB (host has ${HOST_MEM_MIB} MiB)"
    INIT_FLAGS+=("--vm" "-d" "root,size=25GiB" "-c" "limits.memory=${VM_MEM_MIB}MiB" "-c" "limits.cpu=$HOST_CPUS")
fi

TEMPLATE_NAME="foreman-template-base"
BUILD_NAME="foreman-build-base-tmp"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

# Build --env flags to forward proxy settings into the container.
# When running inside a foreman VM (internet=False), the container has no
# direct network access — all HTTP traffic must go through the proxy.
EXEC_ENV_FLAGS=()
if [[ -n "${HTTP_PROXY:-}" ]]; then
    EXEC_ENV_FLAGS+=("--env" "HTTP_PROXY=$HTTP_PROXY" "--env" "http_proxy=$HTTP_PROXY")
fi
if [[ -n "${HTTPS_PROXY:-}" ]]; then
    EXEC_ENV_FLAGS+=("--env" "HTTPS_PROXY=$HTTPS_PROXY" "--env" "https_proxy=$HTTPS_PROXY")
fi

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

if [[ ${#EXEC_ENV_FLAGS[@]} -gt 0 ]]; then
    # Behind a MITM proxy — push its CA cert so it's picked up when
    # container_build.sh installs ca-certificates (which runs
    # update-ca-certificates automatically, picking up certs from
    # /usr/local/share/ca-certificates/).  The fresh image doesn't
    # have update-ca-certificates yet, but apt uses HTTP (not HTTPS)
    # so the networking check works without the cert in the trust store.
    MITM_CA="/usr/local/share/ca-certificates/foreman-ca.crt"
    if [[ -f "$MITM_CA" ]]; then
        echo "==> Pushing MITM CA certificate into $INSTANCE_TYPE..."
        incus file push -p "$MITM_CA" \
            "$BUILD_NAME/usr/local/share/ca-certificates/foreman-ca.crt"
    fi
fi

echo "==> Waiting for networking..."
incus exec "$BUILD_NAME" "${EXEC_ENV_FLAGS[@]}" -- bash -c \
    'for i in $(seq 1 30); do apt-get update -qq 2>/dev/null && break; sleep 1; done'

echo "==> Pushing build script into $INSTANCE_TYPE..."
incus file push --mode 0755 \
    "$SCRIPT_DIR/container_build.sh" \
    "$BUILD_NAME/tmp/container_build.sh"

echo "==> Pushing foreman helper scripts into $INSTANCE_TYPE..."
incus exec "$BUILD_NAME" -- mkdir -p /tmp/foreman-helpers
for script in "$SCRIPT_DIR"/foreman-helpers/foreman-*; do
    incus file push --mode 0755 \
        "$script" \
        "$BUILD_NAME/tmp/foreman-helpers/$(basename "$script")"
done

echo "==> Running base build script inside $INSTANCE_TYPE..."
incus exec "$BUILD_NAME" "${EXEC_ENV_FLAGS[@]}" -- /tmp/container_build.sh

echo "==> Verifying base installation..."
incus exec "$BUILD_NAME" -- node --version
incus exec "$BUILD_NAME" -- uv --version
incus exec "$BUILD_NAME" -- ruff --version
echo "==> Stopping build $INSTANCE_TYPE..."
incus stop "$BUILD_NAME"

echo "==> Removing old template (if any)..."
incus delete "$TEMPLATE_NAME" 2>/dev/null || true

echo "==> Creating template from build $INSTANCE_TYPE..."
incus copy "$BUILD_NAME" "$TEMPLATE_NAME"

if [[ "$INSTANCE_TYPE" == "vm" ]]; then
    echo "==> Enabling virtio-balloon free page reporting..."
    incus config set "$TEMPLATE_NAME" raw.qemu.conf='[device "qemu_balloon"]
free-page-reporting = "on"'
fi

echo "==> Cleaning up build $INSTANCE_TYPE..."
incus delete "$BUILD_NAME"

echo "==> Done! Base template '$TEMPLATE_NAME' ($INSTANCE_TYPE) is ready."
