"""
Will Richards, Oregon State University, 2023

Abstraction layer for the MLX90640
"""

import logging
import math
from multiprocessing import Event
import os
from time import gmtime, monotonic, sleep, strftime, time

import adafruit_mlx90640
import board
import busio
import numpy as np
from PIL import Image

from drivers.DriverBase import DriverBase

FRAME_WIDTH = 32
FRAME_HEIGHT = 24
FRAME_PIXELS = FRAME_WIDTH * FRAME_HEIGHT
MIN_VALID_TEMP_C = -40.0
MAX_VALID_TEMP_C = 300.0
MIN_TEMP_SPAN_C = 1e-6
MAX_INTERPOLATED_PIXELS = 64
DEFAULT_EMISSIVITY = 0.95
DEFAULT_I2C_FREQUENCY = 400000
DEFAULT_MAX_CAPTURE_ATTEMPTS = 3
DEFAULT_FRAME_TIMEOUT_S = 3.0
DEFAULT_POLL_INTERVAL_S = 0.01
DEFAULT_RETRY_BACKOFF_S = 0.1
DEFAULT_MAX_SUBPAGE_READS = 4

_LOW_LEVEL_MLX_METHODS = (
    "_I2CReadWords",
    "_I2CWriteWord",
    "_GetTa",
    "_CalculateTo",
)


def sanitize_frame(
    frame: np.ndarray,
    *,
    min_valid_temp: float = MIN_VALID_TEMP_C,
    max_valid_temp: float = MAX_VALID_TEMP_C,
) -> tuple[np.ndarray, int]:
    """Interpolate non-finite and out-of-range pixels (including -273.15 C bad pixels).

    Returns ``(cleaned_frame, invalid_count)`` where ``cleaned_frame`` is a 1D
    float64 array of length ``FRAME_PIXELS`` and ``invalid_count`` is the number
    of pixels that failed validation before interpolation.
    """
    raw = np.asarray(frame, dtype=np.float64)
    if raw.size != FRAME_PIXELS:
        raise ValueError(
            f"Expected MLX90640 frame with {FRAME_PIXELS} pixels, got {raw.size}"
        )

    grid = raw.reshape((FRAME_HEIGHT, FRAME_WIDTH)).copy()
    valid = np.isfinite(grid) & (grid >= min_valid_temp) & (grid <= max_valid_temp)
    invalid_count = int(FRAME_PIXELS - np.count_nonzero(valid))
    if invalid_count == 0:
        return grid.reshape(-1), 0

    if invalid_count == FRAME_PIXELS:
        return np.zeros(FRAME_PIXELS, dtype=np.float64), invalid_count

    # Simultaneous 8-connected neighbor passes avoid directional bias and handle
    # isolated factory-bad pixels as well as small transient clusters.
    while not valid.all():
        updates: list[tuple[int, int, float]] = []
        for r, c in np.argwhere(~valid):
            row = int(r)
            col = int(c)
            r0 = max(0, row - 1)
            r1 = min(FRAME_HEIGHT, row + 2)
            c0 = max(0, col - 1)
            c1 = min(FRAME_WIDTH, col + 2)
            neighbors = grid[r0:r1, c0:c1][valid[r0:r1, c0:c1]]
            if neighbors.size > 0:
                updates.append((row, col, float(np.mean(neighbors))))
        if not updates:
            break
        for row, col, val in updates:
            grid[row, col] = val
            valid[row, col] = True

    if not valid.all():
        grid[~valid] = 0.0

    return grid.reshape(-1), invalid_count


class MLX90640(DriverBase):
    """
    Construct a new instance of the camera
    """

    def __init__(
        self,
        controllerPipe,
        *,
        max_capture_attempts: int = DEFAULT_MAX_CAPTURE_ATTEMPTS,
        frame_timeout_s: float = DEFAULT_FRAME_TIMEOUT_S,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        retry_backoff_s: float = DEFAULT_RETRY_BACKOFF_S,
        max_subpage_reads: int = DEFAULT_MAX_SUBPAGE_READS,
        clock=monotonic,
        sleep_fn=sleep,
    ):
        super().__init__("MLX90640")
        self.loopTime = 0.05
        self.controllerConnection = controllerPipe
        self.MIN_TEMP = 10.0
        self.MAX_TEMP = 50.0
        self.COLORDEPTH = 1000
        # Constant factor by which we scale the thermal image
        # In this case, take (32, 24) and scale to (800, 600)
        self.INTERPOLATE_FACTOR = 25
        self.max_capture_attempts = max(1, int(max_capture_attempts))
        self.frame_timeout_s = max(0.0, float(frame_timeout_s))
        self.poll_interval_s = max(0.0, float(poll_interval_s))
        self.retry_backoff_s = max(0.0, float(retry_backoff_s))
        self.max_subpage_reads = max(2, int(max_subpage_reads))
        self._clock = clock
        self._sleep = sleep_fn
        self.mlx = None
        self.i2c = None
        self.colormap = self._generate_cmap()
        self.events = {"CAPTURE": Event()}

    def _set_initialized(self, flag: bool) -> None:
        self.initialized = bool(flag)
        if getattr(self, "data", None) and "initialized" in self.data:
            self.data["initialized"].value = 1 if flag else 0

    """
    Initialize a new instance of our thermal camera
    """

    def initialize(self):
        i2c = None
        try:
            i2c = busio.I2C(board.SCL, board.SDA, frequency=DEFAULT_I2C_FREQUENCY)
            mlx = adafruit_mlx90640.MLX90640(i2c)
            mlx.refresh_rate = adafruit_mlx90640.RefreshRate.REFRESH_2_HZ
        except (ValueError, RuntimeError, OSError) as exc:
            logging.error("Failed to initialize MLX90640: %s", exc)
            if i2c is not None:
                try:
                    i2c.deinit()
                except Exception:
                    pass
            self.i2c = None
            self.mlx = None
            self._set_initialized(False)
            return

        self.i2c = i2c
        self.mlx = mlx
        logging.info("Successfully initialized MLX90640!")
        self._set_initialized(True)

    def _supports_low_level_subpages(self) -> bool:
        mlx_type = type(self.mlx)
        return all(
            callable(getattr(mlx_type, attr, None)) for attr in _LOW_LEVEL_MLX_METHODS
        )

    def _get_frame_data_with_timeout(
        self, frame_data: list[int], deadline: float
    ) -> int:
        data_ready = 0
        cnt = 0
        status_register = [0]
        control_register = [0]

        while data_ready == 0:
            if self._clock() >= deadline:
                raise RuntimeError("Timed out waiting for MLX90640 data ready")
            self.mlx._I2CReadWords(0x8000, status_register)
            data_ready = status_register[0] & 0x0008
            if data_ready == 0:
                remaining = deadline - self._clock()
                if remaining <= 0:
                    raise RuntimeError("Timed out waiting for MLX90640 data ready")
                if self.poll_interval_s > 0:
                    self._sleep(min(self.poll_interval_s, remaining))

        while (data_ready != 0) and (cnt < 5):
            if self._clock() >= deadline:
                raise RuntimeError("Timed out reading MLX90640 frame data")
            self.mlx._I2CWriteWord(0x8000, 0x0030)
            self.mlx._I2CReadWords(0x0400, frame_data, end=832)

            self.mlx._I2CReadWords(0x8000, status_register)
            data_ready = status_register[0] & 0x0008
            cnt += 1

        if cnt > 4:
            raise RuntimeError("Too many retries")

        self.mlx._I2CReadWords(0x800D, control_register)
        frame_data[832] = control_register[0]
        frame_data[833] = status_register[0] & 0x0001
        return frame_data[833]

    def _read_frame(self, frame: np.ndarray) -> None:
        if not self._supports_low_level_subpages():
            self.mlx.getFrame(frame)
            return

        deadline = self._clock() + self.frame_timeout_s
        raw_frame = [0] * 834
        seen_subpages: set[int] = set()
        ta_shift = getattr(adafruit_mlx90640, "OPENAIR_TA_SHIFT", 8)

        for _ in range(self.max_subpage_reads):
            if len(seen_subpages) >= 2:
                break
            status = self._get_frame_data_with_timeout(raw_frame, deadline)
            if status not in (0, 1):
                raise RuntimeError(f"Frame data error: invalid subpage {status}")
            tr = self.mlx._GetTa(raw_frame) - ta_shift
            self.mlx._CalculateTo(raw_frame, DEFAULT_EMISSIVITY, tr, frame)
            seen_subpages.add(status)

        if seen_subpages != {0, 1}:
            raise RuntimeError(
                f"Incomplete MLX90640 frame: captured subpages {sorted(seen_subpages)}"
            )

    def _capture_sanitized_frame(self) -> np.ndarray:
        last_error: Exception | None = None

        for attempt in range(1, self.max_capture_attempts + 1):
            frame = np.full(FRAME_PIXELS, np.nan, dtype=np.float64)
            try:
                self._read_frame(frame)
                cleaned, invalid_count = sanitize_frame(frame)
                if invalid_count > MAX_INTERPOLATED_PIXELS:
                    raise RuntimeError(
                        f"MLX90640 frame has too many invalid pixels "
                        f"({invalid_count}/{FRAME_PIXELS})"
                    )
                if invalid_count > 0:
                    logging.debug(
                        "Interpolated %d invalid MLX90640 pixel(s)", invalid_count
                    )
                return cleaned
            except (ValueError, RuntimeError, OSError) as exc:
                last_error = exc
                logging.warning(
                    "MLX90640 capture attempt %d/%d failed: %s",
                    attempt,
                    self.max_capture_attempts,
                    exc,
                )
                if attempt < self.max_capture_attempts and self.retry_backoff_s > 0:
                    self._sleep(self.retry_backoff_s * attempt)

        raise RuntimeError(
            f"MLX90640 capture failed after {self.max_capture_attempts} attempts: "
            f"{last_error}"
        )

    def _save_image_atomic(self, img: Image.Image, output_path: str) -> None:
        tmp_path = f"{output_path}.tmp"
        try:
            img.save(tmp_path, format="JPEG")
            os.replace(tmp_path, output_path)
        except Exception:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            raise

    def _capture_and_save(self) -> dict[str, str]:
        frame = self._capture_sanitized_frame()
        img = self.frame_to_image(frame)
        fname = self._formatFileName("heatmap.jpg")
        self._save_image_atomic(img, fname)
        return {"heatmapImage": fname}

    """
    If a measurement is requested in the form of the CAPTURE event then capture a new image from the camera
    """

    def measure(self) -> None:
        capture_event = self.getEvent("CAPTURE")
        if not capture_event.is_set():
            return

        result: dict[str, str] = {"error": "MLX90640 capture aborted"}
        try:
            if self.mlx is None:
                result = {"error": "MLX90640 sensor is not initialized"}
            else:
                result = self._capture_and_save()
        except Exception as exc:
            logging.error("MLX90640 capture failed: %s", exc)
            result = {"error": str(exc)}
        finally:
            try:
                self.controllerConnection.send(result)
            except Exception as exc:
                logging.error("Failed to send MLX90640 result over pipe: %s", exc)
            capture_event.clear()

    """
    Clean up hardware for shutdown
    """

    def kill(self):
        if self.i2c is not None:
            try:
                self.i2c.deinit()
            except Exception as exc:
                logging.warning("Error while deinitializing MLX90640 I2C bus: %s", exc)
            finally:
                self.i2c = None
        self.mlx = None
        self._set_initialized(False)

    """
    Convert MLX raw sensor reading to image
    """

    def frame_to_image(self, frame: np.ndarray) -> Image.Image:
        cleaned, _ = sanitize_frame(frame)
        img = Image.new("RGB", (FRAME_WIDTH, FRAME_HEIGHT))
        # experimental: min-max based on sensor reading
        self.MIN_TEMP = float(np.min(cleaned))
        self.MAX_TEMP = float(np.max(cleaned))
        colors = self.map_color(cleaned)
        img.putdata(colors)
        img = img.resize(
            (FRAME_WIDTH * self.INTERPOLATE_FACTOR, FRAME_HEIGHT * self.INTERPOLATE_FACTOR),
            Image.BICUBIC,
        )
        return img

    """
    Helper functions for colormap
    """

    def constrain(self, val, min_val, max_val):
        return min(max_val, max(min_val, val))

    def map_value(self, x, in_min, in_max, out_min, out_max):
        span = in_max - in_min
        if not math.isfinite(span) or abs(span) < MIN_TEMP_SPAN_C:
            return out_min
        return (x - in_min) * (out_max - out_min) / span + out_min

    def gaussian(self, x, a, b, c, d=0):
        return a * math.exp(-((x - b) ** 2) / (2 * c**2)) + d

    """
    Map MLX raw sensor reading to colorized values
    """

    def map_color(self, frame: np.ndarray) -> list:
        values = np.asarray(frame, dtype=np.float64)
        temp_span = self.MAX_TEMP - self.MIN_TEMP

        if not math.isfinite(temp_span) or temp_span < MIN_TEMP_SPAN_C:
            color_indices = np.zeros(values.shape, dtype=int)
        else:
            # Map temperatures to 0-(COLORDEPTH - 1) range
            scaled = (values - self.MIN_TEMP) * (self.COLORDEPTH - 1) / temp_span
            scaled = np.nan_to_num(
                scaled, nan=0.0, posinf=self.COLORDEPTH - 1, neginf=0.0
            )
            color_indices = np.clip(scaled, 0, self.COLORDEPTH - 1).astype(int)

        # Map indices to RGB tuples from self.colormap
        return [self.colormap[idx] for idx in color_indices]

    """
    Generate colormap used by map_color
    """

    def _generate_cmap(self):
        # the list of colors we can choose from
        heatmap = [
            (0.0, (0, 0, 0)),
            (0.20, (0, 0, 0.5)),
            (0.40, (0, 0.5, 0)),
            (0.60, (0.5, 0, 0)),
            (0.80, (0.75, 0.75, 0)),
            (0.90, (1.0, 0.75, 0)),
            (1.00, (1.0, 1.0, 1.0)),
        ]

        colormap = [0] * self.COLORDEPTH

        def gradient(x, width, cmap, spread=1):
            width = float(width)
            r = sum(
                self.gaussian(x, p[1][0], p[0] * width, width / (spread * len(cmap)))
                for p in cmap
            )
            g = sum(
                self.gaussian(x, p[1][1], p[0] * width, width / (spread * len(cmap)))
                for p in cmap
            )
            b = sum(
                self.gaussian(x, p[1][2], p[0] * width, width / (spread * len(cmap)))
                for p in cmap
            )
            r = int(self.constrain(r * 255, 0, 255))
            g = int(self.constrain(g * 255, 0, 255))
            b = int(self.constrain(b * 255, 0, 255))
            return r, g, b

        for i in range(self.COLORDEPTH):
            colormap[i] = gradient(i, self.COLORDEPTH, heatmap)

        return colormap

    """
    Generate timestamped file name for thermal image
    """

    def _formatFileName(self, fileName: str):
        currentTime = time()
        fileNameSplit = fileName.split(".")
        outputFile = strftime(
            f"../data/{fileNameSplit[0]}_%Y-%m-%d--%H-%M-%S.{fileNameSplit[1]}",
            gmtime(currentTime),
        )
        return outputFile
