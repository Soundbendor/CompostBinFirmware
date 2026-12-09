#!/bin/sh
set -eu

# In privileged Balena containers, Compose forbids host bind-mounts under
# `volumes:`, and `/dev` is a static container tmpfs snapshot. Mount kernel
# devtmpfs temporarily and bind-mount `/dev/bus/usb` and `/dev/snd` so USB
# re-enumeration after RealSense `hardware_reset()` updates device nodes live
# without running a duplicate udevd inside the container.
HOST_DEV="/tmp/.host-dev"
if mkdir -p "$HOST_DEV" 2>/dev/null && mount -t devtmpfs devtmpfs "$HOST_DEV" 2>/dev/null; then
    for subdir in bus/usb snd; do
        if [ -d "$HOST_DEV/$subdir" ]; then
            mkdir -p "/dev/$subdir"
            mount --bind "$HOST_DEV/$subdir" "/dev/$subdir" 2>/dev/null || true
        fi
    done
    umount "$HOST_DEV" 2>/dev/null || true
fi
rmdir "$HOST_DEV" 2>/dev/null || true

exec "$@"
