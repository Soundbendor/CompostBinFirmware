"""Unit tests for MLX90640 bad-pixel interpolation, bounded capture retries, and error handling."""

from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image
import pytest

from drivers.sensors import MLX90640 as mlx_module
from drivers.sensors.MLX90640 import (
    FRAME_HEIGHT,
    FRAME_PIXELS,
    FRAME_WIDTH,
    MLX90640,
    sanitize_frame,
)


class FakeClock:
    def __init__(self, start: float = 0.0, step: float = 0.0):
        self.now = start
        self.step = step
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        current = self.now
        self.now += self.step
        return current

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeHighLevelMLX:
    """Fake MLX sensor exposing only getFrame()."""

    def __init__(self, behavior):
        self._behavior = behavior
        self.calls = 0

    def getFrame(self, framebuf):
        self.calls += 1
        return self._behavior(self.calls, framebuf)


class FakeLowLevelMLX:
    """Fake MLX sensor mimicking adafruit_mlx90640 low-level register/subpage API."""

    def __init__(
        self,
        *,
        status_sequence: list[int],
        bad_pixels: set[int] | None = None,
        base_temp: float = 24.0,
    ):
        self._status_iter = iter(status_sequence)
        self._last_status = status_sequence[-1] if status_sequence else 0
        self.bad_pixels = set(bad_pixels or ())
        self.base_temp = base_temp
        self.read_words_calls: list[int] = []
        self.write_words_calls: list[tuple[int, int]] = []
        self.subpages_calculated: list[int] = []

    def _I2CReadWords(self, addr: int, buffer, *, end=None):
        self.read_words_calls.append(addr)
        if addr == 0x8000:
            buffer[0] = next(self._status_iter, self._last_status)
        elif addr == 0x800D:
            buffer[0] = 0x1901  # chessboard mode
        elif addr == 0x0400:
            count = end if end is not None else len(buffer)
            for idx in range(count):
                buffer[idx] = 0

    def _I2CWriteWord(self, addr: int, data: int):
        self.write_words_calls.append((addr, data))

    def _GetTa(self, frame_data):
        return 30.0

    def _CalculateTo(self, frame_data, emissivity, tr, result):
        subpage = frame_data[833]
        self.subpages_calculated.append(subpage)
        for pixel in range(FRAME_PIXELS):
            if pixel in self.bad_pixels:
                result[pixel] = -273.15
                continue
            row = pixel // FRAME_WIDTH
            col = pixel % FRAME_WIDTH
            chess = (row + col) % 2
            if chess == subpage:
                result[pixel] = self.base_temp + (row / FRAME_HEIGHT) * 10.0


def _build_driver(pipe=None, **kwargs) -> tuple[MLX90640, Mock]:
    conn = pipe if pipe is not None else Mock()
    kwargs.setdefault("retry_backoff_s", 0.0)
    kwargs.setdefault("poll_interval_s", 0.01)
    driver = MLX90640(conn, **kwargs)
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
    # Must not mutate caller's input buffer
    assert original_copy[0, 0] == -273.15


def test_sanitize_frame_interpolates_adjacent_bad_cluster_across_passes():
    grid = np.full((FRAME_HEIGHT, FRAME_WIDTH), 30.0, dtype=np.float64)
    grid[5:8, 5:8] = -273.15  # 3x3 block including center with no immediate valid neighbors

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
    # Realistic 18..38 C gradient with factory-bad -273.15 C pixel
    frame = np.linspace(18.0, 38.0, FRAME_PIXELS)
    frame[100] = -273.15
    frame[400] = np.nan

    img = driver.frame_to_image(frame)

    assert img.size == (FRAME_WIDTH * driver.INTERPOLATE_FACTOR, FRAME_HEIGHT * driver.INTERPOLATE_FACTOR)
    assert img.mode == "RGB"
    assert 17.9 <= driver.MIN_TEMP <= 18.1
    assert 37.9 <= driver.MAX_TEMP <= 38.1
    # Colormap should span dark low end to bright high end rather than collapsing to top 3%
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

    # Direct map_color call with NaN/inf and degenerate bounds should never raise IndexError
    driver.MIN_TEMP = 20.0
    driver.MAX_TEMP = 20.0
    colors = driver.map_color(np.array([20.0, np.nan, np.inf, -np.inf]))
    assert len(colors) == 4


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

    # Failure path: deinit I2C and stay cleanly uninitialized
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

    driver.mlx = FakeHighLevelMLX(fill_frame)
    driver.getEvent("CAPTURE").set()

    driver.measure()

    assert driver.mlx.calls == 1
    assert not driver.getEvent("CAPTURE").is_set()
    conn.send.assert_called_once_with({"heatmapImage": str(out_path)})
    assert out_path.exists()
    assert not Path(f"{out_path}.tmp").exists()
    with Image.open(out_path) as saved:
        assert saved.size == (800, 600)
        assert saved.format == "JPEG"


def test_measure_retries_value_runtime_and_os_errors_and_recovers(tmp_path):
    driver, conn = _build_driver(max_capture_attempts=3)
    out_path = tmp_path / "heatmap_retry.jpg"
    driver._formatFileName = Mock(return_value=str(out_path))

    def flaky(call_num, buf):
        if call_num == 1:
            raise ValueError("math domain error")
        if call_num == 2:
            raise OSError("I2C bus timeout")
        buf[:] = np.linspace(19.0, 31.0, FRAME_PIXELS)

    driver.mlx = FakeHighLevelMLX(flaky)
    driver.getEvent("CAPTURE").set()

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
def test_measure_exhausted_retries_replies_error_clears_event_and_skips_save(
    tmp_path, exc
):
    driver, conn = _build_driver(max_capture_attempts=3)
    out_path = tmp_path / "should_not_exist.jpg"
    driver._formatFileName = Mock(return_value=str(out_path))

    def always_fail(_call_num, _buf):
        raise exc

    driver.mlx = FakeHighLevelMLX(always_fail)
    driver.getEvent("CAPTURE").set()

    driver.measure()

    assert driver.mlx.calls == 3
    assert not driver.getEvent("CAPTURE").is_set()
    assert not out_path.exists()
    conn.send.assert_called_once()
    payload = conn.send.call_args.args[0]
    assert "error" in payload
    assert str(exc) in payload["error"]


def test_measure_rejects_half_checkerboard_frame_and_recovers(tmp_path):
    driver, conn = _build_driver(max_capture_attempts=2)
    out_path = tmp_path / "heatmap_checkerboard.jpg"
    driver._formatFileName = Mock(return_value=str(out_path))

    def half_then_full(call_num, buf):
        if call_num == 1:
            # Simulate only one subpage populated (384 pixels left as NaN)
            buf[::2] = 24.0
        else:
            buf[:] = np.linspace(20.0, 30.0, FRAME_PIXELS)

    driver.mlx = FakeHighLevelMLX(half_then_full)
    driver.getEvent("CAPTURE").set()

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


def test_low_level_capture_waits_for_distinct_subpages_0_and_1(tmp_path):
    clock = FakeClock()
    driver, conn = _build_driver(
        frame_timeout_s=2.0,
        max_subpage_reads=4,
        clock=clock,
        sleep_fn=clock.sleep,
    )
    out_path = tmp_path / "heatmap_subpages.jpg"
    driver._formatFileName = Mock(return_value=str(out_path))

    # Subpage 0 ready -> cleared (subpage 0), duplicate subpage 0 -> cleared (subpage 0),
    # then subpage 1 ready -> cleared (subpage 1).
    fake_mlx = FakeLowLevelMLX(
        status_sequence=[
            0x0000,  # wait poll once
            0x0008,  # dataReady for subpage 0
            0x0000,  # post-read clear, subpage 0
            0x0008,  # duplicate subpage 0 ready
            0x0000,  # post-read clear, subpage 0
            0x0009,  # dataReady for subpage 1
            0x0001,  # post-read clear, subpage 1
        ],
        bad_pixels={10, 500},
    )
    driver.mlx = fake_mlx
    driver.getEvent("CAPTURE").set()

    driver.measure()

    assert fake_mlx.subpages_calculated == [0, 0, 1]
    assert clock.sleeps == [0.01]
    assert not driver.getEvent("CAPTURE").is_set()
    conn.send.assert_called_once_with({"heatmapImage": str(out_path)})
    assert out_path.exists()
    assert 23.5 <= driver.MIN_TEMP <= 25.0


def test_low_level_capture_times_out_when_data_ready_never_asserts(tmp_path):
    clock = FakeClock()
    driver, conn = _build_driver(
        max_capture_attempts=2,
        frame_timeout_s=0.05,
        poll_interval_s=0.02,
        clock=clock,
        sleep_fn=clock.sleep,
    )
    driver._formatFileName = Mock(return_value=str(tmp_path / "never.jpg"))

    # Status register bit 3 (0x0008) stays 0 forever
    driver.mlx = FakeLowLevelMLX(status_sequence=[0x0000])
    driver.getEvent("CAPTURE").set()

    driver.measure()

    assert not driver.getEvent("CAPTURE").is_set()
    conn.send.assert_called_once()
    payload = conn.send.call_args.args[0]
    assert "error" in payload
    assert "Timed out" in payload["error"]


def test_low_level_capture_fails_on_too_many_ram_overwrite_retries(tmp_path):
    clock = FakeClock()
    driver, conn = _build_driver(
        max_capture_attempts=1,
        frame_timeout_s=1.0,
        clock=clock,
        sleep_fn=clock.sleep,
    )
    driver._formatFileName = Mock(return_value=str(tmp_path / "never.jpg"))

    # dataReady stays asserted after every read -> triggers cnt > 4 "Too many retries"
    driver.mlx = FakeLowLevelMLX(status_sequence=[0x0008])
    driver.getEvent("CAPTURE").set()

    driver.measure()

    assert not driver.getEvent("CAPTURE").is_set()
    conn.send.assert_called_once()
    payload = conn.send.call_args.args[0]
    assert "error" in payload
    assert "Too many retries" in payload["error"]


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
