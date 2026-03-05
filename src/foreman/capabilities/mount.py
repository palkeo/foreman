"""Mount capability: bind-mount a host directory into the container."""

from __future__ import annotations

import hashlib

from foreman import incus
from foreman.capabilities import Capability, SetupContext
from foreman.config import MountConfig


def _device_name(dest: str) -> str:
    """Derive a unique Incus device name from the container path.

    Incus device names are limited to ~32 characters, so we hash the
    dest path rather than slugifying it (which could collide or truncate).
    """
    h = hashlib.sha256(dest.encode()).hexdigest()[:16]
    return f"foreman-mount-{h}"


class MountCapability(Capability):
    """Mounts a single host directory into the container."""

    name = "mount"

    def __init__(self, mount: MountConfig) -> None:
        self.mount = mount

    def pre_start_container(self, ctx: SetupContext) -> None:
        incus.add_disk_device(
            ctx.session.container_name,
            _device_name(self.mount.dest),
            self.mount.source,
            self.mount.dest,
            readonly=self.mount.read_only,
        )

    def prompt_notes(self) -> str:
        return self.mount.prompt
