"""Crash-safe atomic file writes with file and parent-directory fsync."""

from __future__ import annotations

import os
import tempfile
from contextlib import suppress
from pathlib import Path


def fsync_directory(directory: str | os.PathLike[str]) -> None:
    """Best-effort fsync of ``directory`` so atomic renames survive power loss."""
    try:
        dir_fd = os.open(os.fspath(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        with suppress(OSError):
            os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def atomic_write_text(
    target_path: str | os.PathLike[str],
    content: str,
    *,
    prefix: str | None = None,
    mode: int | None = None,
) -> Path:
    """Write ``content`` to a sibling temp file, fsync it, atomically replace, and fsync dir."""
    target = Path(target_path)
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)

    temp_prefix = prefix if prefix is not None else f".{target.name}."
    fd, temp_path = tempfile.mkstemp(prefix=temp_prefix, suffix=".tmp", dir=parent)
    fd_open = True
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd_open = False
            if mode is not None:
                os.fchmod(handle.fileno(), mode)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, target)
        fsync_directory(parent)
    except BaseException:
        if fd_open:
            with suppress(OSError):
                os.close(fd)
        with suppress(OSError):
            os.unlink(temp_path)
        raise
    return target
