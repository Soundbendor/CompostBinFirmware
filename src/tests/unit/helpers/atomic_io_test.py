"""Unit tests for crash-safe atomic file writes."""

from __future__ import annotations

import os
import stat
from unittest.mock import patch

import pytest

from helpers.atomic_io import atomic_write_text


def test_atomic_write_text_writes_content_mode_and_fsyncs_file_and_dir(tmp_path):
    target = tmp_path / "nested" / "credentials.json"
    fsync_fds: list[int] = []

    with patch("helpers.atomic_io.os.fsync", side_effect=fsync_fds.append):
        result = atomic_write_text(target, '{"ok": true}\n', prefix=".creds.", mode=0o600)

    assert result == target
    assert target.read_text(encoding="utf-8") == '{"ok": true}\n'
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o600
    # Once for the temp file, once for the parent directory.
    assert len(fsync_fds) == 2
    assert [p.name for p in target.parent.iterdir()] == ["credentials.json"]


@pytest.mark.parametrize("exc_cls", [OSError, KeyboardInterrupt])
def test_atomic_write_text_cleans_up_temp_file_and_preserves_existing_on_failure(tmp_path, exc_cls):
    target = tmp_path / "state.txt"
    target.write_text("previous-good-state", encoding="utf-8")

    with (
        patch("helpers.atomic_io.os.replace", side_effect=exc_cls("interrupted")),
        pytest.raises(exc_cls),
    ):
        atomic_write_text(target, "new-state")

    assert target.read_text(encoding="utf-8") == "previous-good-state"
    assert [p.name for p in tmp_path.iterdir()] == ["state.txt"]
