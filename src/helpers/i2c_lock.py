"""
Cross-process and thread-safe advisory lock for shared Linux I2C buses.

Today the firmware runs I2C sensor drivers (NAU7802, MLX90640, BME688) in
separate ``multiprocessing`` workers sharing ``/dev/i2c-1``. Wrapping individual
bus transactions in ``I2CBusLock`` prevents interleaved register reads/writes
across processes while also remaining thread-safe within a single process.
"""

from __future__ import annotations

from contextlib import AbstractContextManager
import fcntl
import os
import threading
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
            parent = os.path.dirname(self.lock_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o666)
            fcntl.flock(fd, fcntl.LOCK_EX)
            self._fd = fd
            return self
        except Exception:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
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
