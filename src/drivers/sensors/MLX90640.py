"""
Will Richards, Oregon State University, 2023

Abstraction layer for the MLX90640
"""

from __future__ import annotations

import logging
import math
import os
from contextlib import AbstractContextManager, suppress
from multiprocessing import Event
from time import gmtime, sleep, strftime, time
from typing import Any

import adafruit_mlx90640
import board
import busio
import numpy as np
from PIL import Image

from drivers.DriverBase import DriverBase
from helpers.i2c_lock import DEFAULT_I2C_LOCK_PATH, I2CBusLock

FRAME_WIDTH = 32
FRAME_HEIGHT = 24
FRAME_PIXELS = FRAME_WIDTH * FRAME_HEIGHT
MIN_VALID_TEMP_C = -40.0
MAX_VALID_TEMP_C = 300.0
MIN_TEMP_SPAN_C = 1e-6
MAX_INTERPOLATED_PIXELS = 16
I2C_FREQUENCY = 400000
MAX_CAPTURE_ATTEMPTS = 3
RETRY_BACKOFF_S = 0.1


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
        raise ValueError(f"Expected MLX90640 frame with {FRAME_PIXELS} pixels, got {raw.size}")

    grid = raw.reshape((FRAME_HEIGHT, FRAME_WIDTH)).copy()
    valid = np.isfinite(grid) & (grid >= min_valid_temp) & (grid <= max_valid_temp)
    invalid_count = int(FRAME_PIXELS - np.count_nonzero(valid))
    if invalid_count == 0:
        return grid.reshape(-1), 0
    if invalid_count == FRAME_PIXELS:
        return np.zeros(FRAME_PIXELS, dtype=np.float64), invalid_count

    frame_mean = float(np.mean(grid[valid]))
    updates: list[tuple[int, int, float]] = []
    for r, c in np.argwhere(~valid):
        row, col = int(r), int(c)
        r0, r1 = max(0, row - 1), min(FRAME_HEIGHT, row + 2)
        c0, c1 = max(0, col - 1), min(FRAME_WIDTH, col + 2)
        neighbors = grid[r0:r1, c0:c1][valid[r0:r1, c0:c1]]
        val = float(np.mean(neighbors)) if neighbors.size > 0 else frame_mean
        updates.append((row, col, val))

    for row, col, val in updates:
        grid[row, col] = val

    return grid.reshape(-1), invalid_count


class LockedI2C:
    """Thin ``busio.I2C`` adapter that serializes each wire transfer under ``lock``.

    Acquiring the shared bus lock per transfer rather than across
    ``adafruit_mlx90640.MLX90640.getFrame()`` avoids holding ``/dev/i2c-1``
    across 500 ms subpage waits and pure-Python temperature math.
    """

    def __init__(self, i2c: Any, lock: AbstractContextManager[Any]) -> None:
        self._i2c = i2c
        self._lock = lock

    def try_lock(self) -> bool:
        return bool(self._i2c.try_lock())

    def unlock(self) -> None:
        self._i2c.unlock()

    def writeto(self, *args: Any, **kwargs: Any) -> Any:
        with self._lock:
            return self._i2c.writeto(*args, **kwargs)

    def readfrom_into(self, *args: Any, **kwargs: Any) -> Any:
        with self._lock:
            return self._i2c.readfrom_into(*args, **kwargs)

    def writeto_then_readfrom(self, *args: Any, **kwargs: Any) -> Any:
        with self._lock:
            return self._i2c.writeto_then_readfrom(*args, **kwargs)

    def deinit(self) -> None:
        self._i2c.deinit()


class MLX90640(DriverBase):
    """
    Construct a new instance of the camera
    """

    def __init__(
        self,
        controller_pipe: Any,
        *,
        i2c_lock: AbstractContextManager[Any] | None = None,
        lock_path: str = DEFAULT_I2C_LOCK_PATH,
    ) -> None:
        super().__init__("MLX90640")
        self.loopTime = 0.05
        self.controllerConnection = controller_pipe
        self._i2c_lock: AbstractContextManager[Any] = (
            i2c_lock if i2c_lock is not None else I2CBusLock(lock_path)
        )
        self.MIN_TEMP = 10.0
        self.MAX_TEMP = 50.0
        self.COLORDEPTH = 1000
        # Constant factor by which we scale the thermal image
        # In this case, take (32, 24) and scale to (800, 600)
        self.INTERPOLATE_FACTOR = 25
        self.mlx: Any = None
        self.i2c: Any = None
        self.colormap = self._generate_cmap()
        self.events = {"CAPTURE": Event()}

    def _set_initialized(self, flag: bool) -> None:
        self.initialized = bool(flag)
        if getattr(self, "data", None) and "initialized" in self.data:
            self.data["initialized"].value = 1 if flag else 0

    """
    Initialize a new instance of our thermal camera
    """

    def initialize(self) -> None:
        i2c = None
        try:
            i2c = busio.I2C(board.SCL, board.SDA, frequency=I2C_FREQUENCY)
            locked_i2c: Any = LockedI2C(i2c, self._i2c_lock)
            mlx = adafruit_mlx90640.MLX90640(locked_i2c)
            mlx.refresh_rate = adafruit_mlx90640.RefreshRate.REFRESH_2_HZ
        except (ValueError, RuntimeError, OSError) as exc:
            logging.error("Failed to initialize MLX90640: %s", exc)
            if i2c is not None:
                with suppress(OSError, RuntimeError, ValueError):
                    i2c.deinit()
            self.i2c = None
            self.mlx = None
            self._set_initialized(False)
            return

        self.i2c = i2c
        self.mlx = mlx
        logging.info("Successfully initialized MLX90640!")
        self._set_initialized(True)

    def _capture_sanitized_frame(self) -> np.ndarray:
        mlx = self.mlx
        if mlx is None:
            raise RuntimeError("MLX90640 sensor is not initialized")

        last_error: Exception | None = None

        for attempt in range(1, MAX_CAPTURE_ATTEMPTS + 1):
            frame = np.full(FRAME_PIXELS, np.nan, dtype=np.float64)
            try:
                mlx.getFrame(frame)
                cleaned, invalid_count = sanitize_frame(frame)
                if invalid_count > MAX_INTERPOLATED_PIXELS:
                    raise RuntimeError(
                        f"MLX90640 frame has too many invalid pixels "
                        f"({invalid_count}/{FRAME_PIXELS})"
                    )
                if invalid_count > 0:
                    logging.debug("Interpolated %d invalid MLX90640 pixel(s)", invalid_count)
                return cleaned
            except (ValueError, RuntimeError, OSError) as exc:
                last_error = exc
                logging.warning(
                    "MLX90640 capture attempt %d/%d failed: %s",
                    attempt,
                    MAX_CAPTURE_ATTEMPTS,
                    exc,
                )
                if attempt < MAX_CAPTURE_ATTEMPTS and RETRY_BACKOFF_S > 0:
                    sleep(RETRY_BACKOFF_S * attempt)

        raise RuntimeError(
            f"MLX90640 capture failed after {MAX_CAPTURE_ATTEMPTS} attempts: {last_error}"
        )

    def _capture_and_save(self) -> dict[str, str]:
        frame = self._capture_sanitized_frame()
        img = self.frame_to_image(frame, sanitize=False)
        fname = self._formatFileName("heatmap.jpg")
        try:
            img.save(fname, format="JPEG")
        except BaseException:
            with suppress(OSError):
                if os.path.exists(fname):
                    os.remove(fname)
            raise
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

    def frame_to_image(self, frame: np.ndarray, *, sanitize: bool = True) -> Image.Image:
        cleaned = sanitize_frame(frame)[0] if sanitize else frame
        img = Image.new("RGB", (FRAME_WIDTH, FRAME_HEIGHT))
        # experimental: min-max based on sensor reading
        self.MIN_TEMP = float(np.min(cleaned))
        self.MAX_TEMP = float(np.max(cleaned))
        colors = self.map_color(cleaned)
        img.putdata(colors)
        img = img.resize(
            (FRAME_WIDTH * self.INTERPOLATE_FACTOR, FRAME_HEIGHT * self.INTERPOLATE_FACTOR),
            Image.Resampling.BICUBIC,
        )
        return img

    """
    Helper functions for colormap
    """

    def constrain(self, val, min_val, max_val):
        return min(max_val, max(min_val, val))

    def gaussian(self, x, a, b, c, d=0):
        return a * math.exp(-((x - b) ** 2) / (2 * c**2)) + d

    """
    Map MLX raw sensor reading to colorized values
    """

    def map_color(self, frame: np.ndarray) -> list:
        values = np.asarray(frame, dtype=np.float64)
        temp_span = self.MAX_TEMP - self.MIN_TEMP

        if temp_span < MIN_TEMP_SPAN_C:
            color_indices = np.zeros(values.shape, dtype=int)
        else:
            # Map temperatures to 0-(COLORDEPTH - 1) range
            scaled = (values - self.MIN_TEMP) * (self.COLORDEPTH - 1) / temp_span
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
                self.gaussian(x, p[1][0], p[0] * width, width / (spread * len(cmap))) for p in cmap
            )
            g = sum(
                self.gaussian(x, p[1][1], p[0] * width, width / (spread * len(cmap))) for p in cmap
            )
            b = sum(
                self.gaussian(x, p[1][2], p[0] * width, width / (spread * len(cmap))) for p in cmap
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

    def _formatFileName(self, file_name: str) -> str:  # noqa: N802
        current_time = time()
        file_name_split = file_name.split(".")
        return strftime(
            f"../data/{file_name_split[0]}_%Y-%m-%d--%H-%M-%S.{file_name_split[1]}",
            gmtime(current_time),
        )
