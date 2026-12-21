"""Shared lock test double for I2C sensor unit tests."""

from __future__ import annotations

from types import TracebackType


class RecordingLock:
    """In-process context manager recording lock depth and enter/exit counts."""

    def __init__(self) -> None:
        self.entered = 0
        self.exited = 0
        self.depth = 0
        self.max_depth = 0

    @property
    def held(self) -> bool:
        return self.depth > 0

    def __enter__(self) -> RecordingLock:
        assert not self.held
        self.entered += 1
        self.depth += 1
        self.max_depth = max(self.max_depth, self.depth)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool:
        assert self.held
        self.depth -= 1
        self.exited += 1
        return False
