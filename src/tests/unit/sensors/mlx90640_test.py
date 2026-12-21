"""Unit tests for MLX90640 bad-pixel interpolation, capture retries, and error handling."""

import pickle
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import numpy as np
import pytest
from PIL import Image

from drivers.sensors import MLX90640 as mlx_module  # noqa: N811
from drivers.sensors.MLX90640 import (
    FRAME_HEIGHT,
    FRAME_PIXELS,
    FRAME_WIDTH,
    MLX90640,
    LockedI2C,
    sanitize_frame,
)
from helpers.i2c_lock import DEFAULT_I2C_LOCK_PATH, I2CBusLock
from tests.unit.common.recording_lock import RecordingLock


class FakeMLX:
    def __init__(self, behavior):
        self._behavior = behavior
        self.calls = 0

    def getFrame(self, framebuf):  # noqa: N802
        self.calls += 1
        return self._behavior(self.calls, framebuf)


def _build_driver(pipe=None) -> tuple[MLX90640, Mock]:
    conn = pipe if pipe is not None else Mock()
    driver = MLX90640(conn)
    driver.testing = True
    driver.data = driver.createDataDict()
    return driver, conn


def test_sanitize_frame_interpolates_bad_nonfinite_and_out_of_range_pixels():
    grid = np.full((FRAME_HEIGHT, FRAME_WIDTH), 25.0, dtype=np.float64)
    grid[0, 0] = -273.15  # corner factory-bad pixel
    grid[0, 15] = np.nan  # edge NaN
    grid[12, 16] = -100.0  # interior below -40 C
    grid[23, 31] = 450.0  # corner above 300 C
    grid[10, 10] = np.inf
    original_copy = grid.copy()

    cleaned, invalid_count = sanitize_frame(grid.reshape(-1))

    assert invalid_count == 5
    assert np.allclose(cleaned, 25.0)
    assert original_copy[0, 0] == -273.15


def test_sanitize_frame_handles_cluster_without_immediate_valid_neighbors():
    grid = np.full((FRAME_HEIGHT, FRAME_WIDTH), 30.0, dtype=np.float64)
    grid[5:8, 5:8] = -273.15  # center (6, 6) has no valid 8-neighbor -> uses frame mean

    cleaned, invalid_count = sanitize_frame(grid.reshape(-1))

    assert invalid_count == 9
    assert np.allclose(cleaned, 30.0)


def test_sanitize_frame_handles_all_invalid_and_rejects_wrong_size():
    cleaned, invalid_count = sanitize_frame(np.full(FRAME_PIXELS, -273.15))
    assert invalid_count == FRAME_PIXELS
    assert cleaned.shape == (FRAME_PIXELS,)
    assert np.all(cleaned == 0.0)

    with pytest.raises(ValueError, match="768"):
        sanitize_frame(np.zeros(10))


def test_frame_to_image_preserves_compost_contrast_with_bad_pixels():
    driver, _ = _build_driver()
    frame = np.linspace(18.0, 38.0, FRAME_PIXELS)
    frame[100] = -273.15
    frame[400] = np.nan

    img = driver.frame_to_image(frame)

    assert img.size == (
        FRAME_WIDTH * driver.INTERPOLATE_FACTOR,
        FRAME_HEIGHT * driver.INTERPOLATE_FACTOR,
    )
    assert img.mode == "RGB"
    assert 17.9 <= driver.MIN_TEMP <= 18.1
    assert 37.9 <= driver.MAX_TEMP <= 38.1
    arr = np.asarray(img)
    assert int(arr.min()) < 30
    assert int(arr.max()) > 220


def test_frame_to_image_and_map_color_handle_flat_and_all_zero_frames_without_crash():
    driver, _ = _build_driver()

    zero_img = driver.frame_to_image(np.zeros(FRAME_PIXELS))
    assert zero_img.size == (800, 600)
    assert driver.MIN_TEMP == 0.0
    assert driver.MAX_TEMP == 0.0

    flat_img = driver.frame_to_image(np.full(FRAME_PIXELS, 22.5))
    assert flat_img.size == (800, 600)

    driver.MIN_TEMP = 20.0
    driver.MAX_TEMP = 20.0
    assert len(driver.map_color(np.full(4, 20.0))) == 4


def test_initialize_sets_refresh_rate_property_and_handles_i2c_failure():
    fake_i2c = Mock()

    class StrictMLX:
        def __init__(self, _i2c):
            self.set_rates: list[int] = []

        @property
        def refresh_rate(self):
            return self.set_rates[-1] if self.set_rates else None

        @refresh_rate.setter
        def refresh_rate(self, value):
            self.set_rates.append(value)

    driver, _ = _build_driver()
    with (
        patch.object(mlx_module.board, "SCL", object(), create=True),
        patch.object(mlx_module.board, "SDA", object(), create=True),
        patch.object(mlx_module.busio, "I2C", return_value=fake_i2c),
        patch.object(mlx_module.adafruit_mlx90640, "MLX90640", StrictMLX),
    ):
        driver.initialize()

    assert driver.initialized is True
    assert driver.data["initialized"].value == 1
    assert driver.mlx.set_rates == [mlx_module.adafruit_mlx90640.RefreshRate.REFRESH_2_HZ]
    assert not hasattr(driver.mlx, "refreshRate")

    failing_i2c = Mock()
    driver2, _ = _build_driver()
    with (
        patch.object(mlx_module.board, "SCL", object(), create=True),
        patch.object(mlx_module.board, "SDA", object(), create=True),
        patch.object(mlx_module.busio, "I2C", return_value=failing_i2c),
        patch.object(
            mlx_module.adafruit_mlx90640,
            "MLX90640",
            side_effect=OSError("I2C NACK"),
        ),
    ):
        driver2.initialize()

    assert driver2.initialized is False
    assert driver2.data["initialized"].value == 0
    assert driver2.mlx is None
    assert driver2.i2c is None
    failing_i2c.deinit.assert_called_once()


def test_measure_breaks_after_first_success_and_saves_valid_jpeg(tmp_path):
    driver, conn = _build_driver()
    out_path = tmp_path / "heatmap_2026-01-02--03-04-05.jpg"
    driver._formatFileName = Mock(return_value=str(out_path))

    def fill_frame(_call_num, buf):
        buf[:] = np.linspace(20.0, 35.0, FRAME_PIXELS)
        buf[50] = -273.15

    driver.mlx = FakeMLX(fill_frame)
    driver.getEvent("CAPTURE").set()

    driver.measure()

    assert driver.mlx.calls == 1
    assert not driver.getEvent("CAPTURE").is_set()
    conn.send.assert_called_once_with({"heatmapImage": str(out_path)})
    assert out_path.exists()
    with Image.open(out_path) as saved:
        assert saved.size == (800, 600)
        assert saved.format == "JPEG"


def test_measure_retries_value_runtime_and_os_errors_and_recovers(tmp_path):
    driver, conn = _build_driver()
    out_path = tmp_path / "heatmap_retry.jpg"
    driver._formatFileName = Mock(return_value=str(out_path))

    def flaky(call_num, buf):
        if call_num == 1:
            raise ValueError("math domain error")
        if call_num == 2:
            raise OSError("I2C bus timeout")
        buf[:] = np.linspace(19.0, 31.0, FRAME_PIXELS)

    driver.mlx = FakeMLX(flaky)
    driver.getEvent("CAPTURE").set()

    with patch.object(mlx_module, "RETRY_BACKOFF_S", 0.0):
        driver.measure()

    assert driver.mlx.calls == 3
    assert not driver.getEvent("CAPTURE").is_set()
    conn.send.assert_called_once_with({"heatmapImage": str(out_path)})
    assert out_path.exists()


@pytest.mark.parametrize(
    "exc",
    [
        ValueError("math domain error"),
        RuntimeError("Too many retries"),
        OSError("I2C NACK"),
    ],
)
def test_measure_exhausted_retries_replies_error_clears_event_and_skips_save(tmp_path, exc):
    driver, conn = _build_driver()
    out_path = tmp_path / "should_not_exist.jpg"
    driver._formatFileName = Mock(return_value=str(out_path))

    def always_fail(_call_num, _buf):
        raise exc

    driver.mlx = FakeMLX(always_fail)
    driver.getEvent("CAPTURE").set()

    with patch.object(mlx_module, "RETRY_BACKOFF_S", 0.0):
        driver.measure()

    assert driver.mlx.calls == 3
    assert not driver.getEvent("CAPTURE").is_set()
    assert not out_path.exists()
    conn.send.assert_called_once()
    payload = conn.send.call_args.args[0]
    assert "error" in payload
    assert str(exc) in payload["error"]


def test_measure_rejects_half_checkerboard_frame_and_recovers(tmp_path):
    driver, conn = _build_driver()
    out_path = tmp_path / "heatmap_checkerboard.jpg"
    driver._formatFileName = Mock(return_value=str(out_path))

    def half_then_full(call_num, buf):
        if call_num == 1:
            # Simulate only one subpage populated (384 pixels left as NaN)
            buf[::2] = 24.0
        else:
            buf[:] = np.linspace(20.0, 30.0, FRAME_PIXELS)

    driver.mlx = FakeMLX(half_then_full)
    driver.getEvent("CAPTURE").set()

    with patch.object(mlx_module, "RETRY_BACKOFF_S", 0.0):
        driver.measure()

    assert driver.mlx.calls == 2
    conn.send.assert_called_once_with({"heatmapImage": str(out_path)})
    assert not driver.getEvent("CAPTURE").is_set()


def test_measure_uninitialized_replies_error_and_clears_capture():
    driver, conn = _build_driver()
    assert driver.mlx is None
    driver.getEvent("CAPTURE").set()

    driver.measure()

    assert not driver.getEvent("CAPTURE").is_set()
    conn.send.assert_called_once()
    assert "error" in conn.send.call_args.args[0]


def test_kill_deinitializes_i2c_and_resets_state():
    driver, _ = _build_driver()
    fake_i2c = Mock()
    driver.i2c = fake_i2c
    driver.mlx = object()
    driver._set_initialized(True)

    driver.kill()

    fake_i2c.deinit.assert_called_once()
    assert driver.i2c is None
    assert driver.mlx is None
    assert driver.initialized is False
    assert driver.data["initialized"].value == 0


def test_locked_i2c_serializes_each_wire_transfer_and_releases_on_error():
    lock = RecordingLock()
    observed: list[tuple[str, int]] = []

    class FakeBusIO:
        def try_lock(self) -> bool:
            observed.append(("try_lock", lock.depth))
            return True

        def unlock(self) -> None:
            observed.append(("unlock", lock.depth))

        def writeto(self, addr: int, buf: bytes, **_kwargs: Any) -> None:
            observed.append(("writeto", lock.depth))

        def readfrom_into(self, addr: int, buf: bytearray, **_kwargs: Any) -> None:
            observed.append(("readfrom_into", lock.depth))

        def writeto_then_readfrom(
            self, addr: int, out_buf: bytes, in_buf: bytearray, **_kwargs: Any
        ) -> None:
            observed.append(("writeto_then_readfrom", lock.depth))
            if addr == 0xFF:
                raise OSError("bus error")

        def deinit(self) -> None:
            observed.append(("deinit", lock.depth))

    locked = LockedI2C(FakeBusIO(), lock)
    assert locked.try_lock() is True
    locked.writeto(0x33, b"\x80\x00")
    locked.readfrom_into(0x33, bytearray(2))
    locked.writeto_then_readfrom(0x33, b"\x80\x00", bytearray(2))
    with pytest.raises(OSError, match="bus error"):
        locked.writeto_then_readfrom(0xFF, b"\x80\x00", bytearray(2))
    locked.unlock()
    locked.deinit()

    assert observed == [
        ("try_lock", 0),
        ("writeto", 1),
        ("readfrom_into", 1),
        ("writeto_then_readfrom", 1),
        ("writeto_then_readfrom", 1),
        ("unlock", 0),
        ("deinit", 0),
    ]
    assert lock.depth == 0
    assert lock.entered == lock.exited == 4
    assert lock.max_depth == 1


def test_mlx90640_uses_per_transfer_locked_i2c_and_releases_lock_between_polls(tmp_path):
    lock = RecordingLock()
    events: list[tuple[str, int]] = []

    class FakeBusIO:
        def writeto_then_readfrom(self, *_args: Any, **_kwargs: Any) -> None:
            events.append(("wire", lock.depth))

        def deinit(self) -> None:
            pass

    class SimMLX:
        def __init__(self, i2c: Any) -> None:
            assert isinstance(i2c, LockedI2C)
            self._i2c = i2c
            self.refresh_rate = None

        def getFrame(self, framebuf: np.ndarray) -> None:  # noqa: N802
            # Subpage poll 1 -> wait/math (lock must be released) -> subpage read 2
            self._i2c.writeto_then_readfrom(0x33, b"\x80\x00", bytearray(2))
            events.append(("between_transfers", lock.depth))
            self._i2c.writeto_then_readfrom(0x33, b"\x04\x00", bytearray(2))
            framebuf[:] = np.linspace(20.0, 32.0, FRAME_PIXELS)

    conn = Mock()
    driver = MLX90640(conn, i2c_lock=lock)
    driver.testing = True
    driver.data = driver.createDataDict()
    out_path = tmp_path / "heatmap_locked.jpg"
    driver._formatFileName = Mock(return_value=str(out_path))

    with (
        patch.object(mlx_module.board, "SCL", object(), create=True),
        patch.object(mlx_module.board, "SDA", object(), create=True),
        patch.object(mlx_module.busio, "I2C", return_value=FakeBusIO()),
        patch.object(mlx_module.adafruit_mlx90640, "MLX90640", SimMLX),
    ):
        driver.initialize()

    driver.getEvent("CAPTURE").set()
    driver.measure()

    assert events == [("wire", 1), ("between_transfers", 0), ("wire", 1)]
    assert lock.depth == 0
    assert lock.entered == lock.exited == 2
    conn.send.assert_called_once_with({"heatmapImage": str(out_path)})


def test_mlx90640_defaults_to_shared_i2c_lock_and_is_picklable(tmp_path):
    default_driver = MLX90640(None)
    assert isinstance(default_driver._i2c_lock, I2CBusLock)
    assert default_driver._i2c_lock.lock_path == DEFAULT_I2C_LOCK_PATH

    custom_path = str(tmp_path / "mlx_i2c1.lock")
    custom_driver = MLX90640(None, lock_path=custom_path)
    custom_driver.events = {}
    restored = pickle.loads(pickle.dumps(custom_driver))
    assert isinstance(restored._i2c_lock, I2CBusLock)
    assert restored._i2c_lock.lock_path == custom_path
    with restored._i2c_lock:
        assert Path(custom_path).exists()
