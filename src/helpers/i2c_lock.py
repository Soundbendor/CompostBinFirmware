"""
Cross-process and thread-safe advisory lock for shared Linux I2C buses.

Today the firmware uses ``I2CBusLock`` to serialize ``/dev/i2c-1`` access
across ``BME688``, ``NAU7802``, ``MLX90640``, and ``calibrate_load_cell.py``. Wrapping
individual bus transactions prevents interleaved register reads/writes across
processes while also remaining thread-safe within a single process.
"""

from __future__ import annotations

import fcntl
import os
import threading
from contextlib import AbstractContextManager, suppress
from types import TracebackType

DEFAULT_I2C_LOCK_PATH = "/tmp/i2c1.lock"


class I2CBusLock(AbstractContextManager["I2CBusLock"]):
    """Advisory lock combining an in-process mutex with ``fcntl.flock``."""

    def __init__(self, lock_path: str = DEFAULT_I2C_LOCK_PATH) -> None:
        self.lock_path = lock_path
        self._thread_lock = threading.Lock()
        self._fd: int | None = None

    def __getstate__(self) -> dict[str, str]:
        return {"lock_path": self.lock_path}

    def __setstate__(self, state: dict[str, str]) -> None:
        self.lock_path = state["lock_path"]
        self._thread_lock = threading.Lock()
        self._fd = None

    def __enter__(self) -> I2CBusLock:
        self._thread_lock.acquire()
        fd: int | None = None
        try:
            try:
                fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o666)
            except FileNotFoundError:
                parent = os.path.dirname(self.lock_path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o666)
            fcntl.flock(fd, fcntl.LOCK_EX)
            self._fd = fd
            return self
        except BaseException:
            if fd is not None:
                with suppress(OSError):
                    os.close(fd)
            self._thread_lock.release()
            raise

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        fd = self._fd
        self._fd = None
        try:
            if fd is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)
        finally:
            self._thread_lock.release()
