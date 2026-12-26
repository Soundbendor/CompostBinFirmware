"""Abstraction layer for the Intel RealSense D401/D405 depth camera.

Will Richards, Oregon State University, 2024.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import logging
import math
from multiprocessing import Event
import os
from pathlib import Path
from time import gmtime, monotonic, sleep, strftime, time
from typing import Any, TypeVar

import numpy as np
from PIL import Image
import pyrealsense2 as rs

from drivers.BalenaTagReporter import (
    REALSENSE_HEALTH_TAG_KEY,
    STATE_DEGRADED,
    STATE_HEALTHY,
    STATE_UNHEALTHY,
    set_tag,
)
from drivers.DriverBase import DriverBase
from helpers.realsense_geometry import (
    CAPTURE_LOW_FILL_WARNING_RATIO,
    DEFAULT_AE_ROI_FRACTION,
    DEFAULT_DEPTH_VIZ_MAX_M,
    DEFAULT_DEPTH_VIZ_MIN_M,
    DEFAULT_MAX_DEPTH_M,
    DEFAULT_MIN_DEPTH_M,
    DepthTelemetry,
    build_and_write_binary_ply,
    colorize_depth_metric_rgb,
    compute_depth_telemetry,
    compute_roi_bounds,
    parse_xy_bounds_env,
)

T = TypeVar("T")

DEFAULT_DEPTH_SCALE = 0.0001
DEFAULT_HIGH_ACCURACY_PRESET_ID = 3.0

# Spatial / temporal filter tuning for stationary close-range compost scans.
SPATIAL_FILTER_OPTIONS: dict[str, float] = {
    "filter_magnitude": 2.0,
    "filter_smooth_alpha": 0.5,
    "filter_smooth_delta": 20.0,
    "holes_fill": 1.0,
}

TEMPORAL_FILTER_OPTIONS: dict[str, float] = {
    "filter_smooth_alpha": 0.4,
    "filter_smooth_delta": 20.0,
    "holes_fill": 3.0,
}


def _parse_float_env(name: str, default: float | None = None) -> float | None:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
        if not math.isfinite(value):
            raise ValueError("must be finite")
        return value
    except ValueError:
        logging.warning("Invalid finite float for %s=%r; using default %r", name, raw, default)
        return default


def _parse_positive_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
        if value <= 0:
            raise ValueError("must be positive")
        return value
    except ValueError:
        logging.warning("Invalid positive int for %s=%r; using default %r", name, raw, default)
        return default


@dataclass(frozen=True)
class RealSenseConfig:
    """Runtime configuration for Intel RealSense D401/D405 capture and recovery."""

    width: int = 848
    height: int = 480
    fps: int = 30
    data_dir: Path = Path("../data")
    warmup_frames: int = 22
    capture_frames: int = 6
    frame_timeout_ms: int = 5000
    max_capture_attempts: int = 3
    white_balance_kelvin: float | None = 4600.0
    manual_exposure_us: float | None = None
    manual_gain: float | None = None
    min_depth_m: float = DEFAULT_MIN_DEPTH_M
    max_depth_m: float = DEFAULT_MAX_DEPTH_M
    depth_viz_min_m: float = DEFAULT_DEPTH_VIZ_MIN_M
    depth_viz_max_m: float = DEFAULT_DEPTH_VIZ_MAX_M
    ae_roi_fraction: float = DEFAULT_AE_ROI_FRACTION
    bin_radius_m: float | None = None
    xy_bounds_m: tuple[float, float, float, float] | None = None
    reset_disconnect_delay_s: float = 2.5
    reset_timeout_s: float = 10.0
    reset_poll_interval_s: float = 0.25
    reset_uvc_settle_delay_s: float = 0.5
    retry_backoff_s: float = 0.5
    chronic_low_fill_threshold: int = 3

    def __post_init__(self) -> None:
        if not isinstance(self.data_dir, Path):
            object.__setattr__(self, "data_dir", Path(self.data_dir))
        if self.bin_radius_m is not None and (
            not math.isfinite(self.bin_radius_m) or self.bin_radius_m <= 0.0
        ):
            object.__setattr__(self, "bin_radius_m", None)

    @classmethod
    def from_env(cls, **overrides: Any) -> RealSenseConfig:
        """Build a configuration populated from environment variables.

        Args:
            **overrides: Explicit non-None field values overriding environment
                variables.

        Returns:
            Populated ``RealSenseConfig`` instance.
        """
        values: dict[str, Any] = {
            "width": _parse_positive_int_env("REALSENSE_WIDTH", cls.width),
            "height": _parse_positive_int_env("REALSENSE_HEIGHT", cls.height),
            "white_balance_kelvin": _parse_float_env(
                "REALSENSE_WHITE_BALANCE_KELVIN", cls.white_balance_kelvin
            ),
            "manual_exposure_us": _parse_float_env("REALSENSE_EXPOSURE_US", None),
            "manual_gain": _parse_float_env("REALSENSE_GAIN", None),
            "bin_radius_m": _parse_float_env("REALSENSE_BIN_RADIUS_M", None),
            "xy_bounds_m": parse_xy_bounds_env(os.environ.get("REALSENSE_XY_BOUNDS_M")),
        }
        values.update({k: v for k, v in overrides.items() if v is not None})
        return cls(**values)


@dataclass(frozen=True)
class CapturedFrame:
    """Materialized NumPy arrays from one filtered RealSense capture session."""

    vertices_hw3: np.ndarray
    color_rgb: np.ndarray
    filtered_depth_raw: np.ndarray
    aligned_depth_raw: np.ndarray
    depth_scale: float


def _save_rgb_jpeg(rgb_image: np.ndarray, output_path: str | Path) -> None:
    Image.fromarray(np.ascontiguousarray(rgb_image), mode="RGB").save(
        output_path, format="JPEG", quality=95
    )


def _extract_vertices_grid(points: Any, height: int, width: int) -> np.ndarray:
    """Convert ``points.get_vertices()`` into an owning ``(H, W, 3)`` float32 grid."""
    raw = np.asanyarray(points.get_vertices())
    if raw.dtype.names:
        verts = raw.view(np.float32).reshape(height, width, 3)
    elif raw.ndim == 3 and raw.shape == (height, width, 3):
        verts = raw
    else:
        verts = raw.reshape(height, width, 3)
    return np.array(verts, dtype=np.float32, copy=True)


def _set_option(
    target: Any, option: Any, value: float, *, clamp: bool = False
) -> None:
    """Safely set an option on a RealSense sensor or post-processing block."""
    if target is None or option is None:
        return
    try:
        if hasattr(target, "supports") and not target.supports(option):
            return
    except Exception:
        return

    val = float(value)
    if clamp and hasattr(target, "get_option_range"):
        try:
            opt_range = target.get_option_range(option)
            if isinstance(opt_range.min, (int, float)) and isinstance(
                opt_range.max, (int, float)
            ):
                val = max(float(opt_range.min), min(float(opt_range.max), val))
        except Exception:
            pass

    try:
        target.set_option(option, val)
    except Exception as exc:
        logging.warning("Unable to set RealSense option %s=%s: %s", option, val, exc)


def _unwrap_filtered_result(
    processed: Any, fallback_frameset: Any, fallback_color: Any
) -> tuple[Any, Any, Any]:
    """Unwrap a composite or depth frame returned by a librealsense filter chain."""
    candidate = processed
    if not hasattr(candidate, "get_depth_frame"):
        is_frameset = getattr(candidate, "is_frameset", None)
        if callable(is_frameset) and is_frameset() is True:
            candidate = candidate.as_frameset()

    if hasattr(candidate, "get_depth_frame"):
        return candidate, candidate.get_depth_frame(), candidate.get_color_frame() or fallback_color

    as_depth = getattr(candidate, "as_depth_frame", None)
    depth_frame = as_depth() if callable(as_depth) else candidate
    return fallback_frameset, depth_frame, fallback_color


class RealsenseCam(DriverBase):
    """Intel RealSense D401/D405 on-demand capture driver.

    Handles disparity-domain spatial/temporal filtering, median-centered binary
    PLY point-cloud export, metric depth visualization, atomic staging, and
    health telemetry.
    """

    def __init__(
        self,
        controllerPipe: Any = None,
        config: RealSenseConfig | None = None,
    ) -> None:
        """Initialize the RealSense driver process state.

        Args:
            controllerPipe: Multiprocessing pipe connection used by ``measure()``
                to return captured file paths (or error dicts) to ``MainController``.
                Optional for standalone callers using ``capture_frame()`` directly.
            config: Optional explicit configuration. Defaults to
                ``RealSenseConfig.from_env()``.
        """
        super().__init__("Realsense")
        self.loopTime = 0.15
        self.config = config if config is not None else RealSenseConfig.from_env()
        self.controllerConnection = controllerPipe

        # RealSense runtime objects (lazily initialized inside the worker process).
        self.realsense_pipeline: Any = None
        self.realsense_config: Any = None
        self.realsense_pointcloud: Any = None
        self.realsense_align: Any = None
        self._pipeline_active = False
        self.depth_scale = DEFAULT_DEPTH_SCALE
        self._consecutive_low_fill_count = 0

        self.events = {"CAPTURE": Event()}

    def _set_initialized(self, flag: bool) -> None:
        self.initialized = bool(flag)
        if getattr(self, "data", None) and "initialized" in self.data:
            self.data["initialized"].value = 1 if flag else 0

    def _ensure_pipeline_objects(self) -> None:
        if self.realsense_pipeline is None:
            self.realsense_pipeline = rs.pipeline()
        if self.realsense_config is None and hasattr(rs, "config"):
            cfg = rs.config()
            cfg.enable_stream(
                rs.stream.color, self.config.width, self.config.height, rs.format.bgr8, self.config.fps
            )
            cfg.enable_stream(
                rs.stream.depth, self.config.width, self.config.height, rs.format.z16, self.config.fps
            )
            self.realsense_config = cfg
        if self.realsense_pointcloud is None and hasattr(rs, "pointcloud"):
            self.realsense_pointcloud = rs.pointcloud()
        if self.realsense_align is None and hasattr(rs, "align"):
            self.realsense_align = rs.align(rs.stream.color)

    def _discard_pipeline_objects(self) -> None:
        self.realsense_pipeline = None
        self.realsense_config = None
        self.realsense_align = None
        self.realsense_pointcloud = None

    def _stop_pipeline_safely(self) -> None:
        if self.realsense_pipeline is not None and self._pipeline_active:
            try:
                self.realsense_pipeline.stop()
            except Exception as exc:
                logging.warning("Ignoring error while stopping RealSense pipeline: %s", exc)
        self._pipeline_active = False

    @contextmanager
    def _streaming_session(self) -> Iterator[Any]:
        """Start the RealSense pipeline for a scoped operation and always stop it."""
        self._ensure_pipeline_objects()
        profile = (
            self.realsense_pipeline.start(self.realsense_config)
            if self.realsense_config is not None
            else self.realsense_pipeline.start()
        )
        self._pipeline_active = True
        try:
            yield profile
        finally:
            self._stop_pipeline_safely()

    def _run_with_reset_retry(
        self,
        action: Callable[[], T],
        *,
        max_attempts: int,
        label: str,
        backoff_s: float = 0.0,
    ) -> T:
        """Run a hardware operation, resetting the USB device between failed attempts."""
        last_error: Exception | None = None
        attempts = max(1, int(max_attempts))

        for attempt in range(1, attempts + 1):
            try:
                return action()
            except Exception as exc:
                last_error = exc
                logging.warning("RealSense %s attempt %d/%d failed: %s", label, attempt, attempts, exc)

            if attempt < attempts:
                self._hardware_reset_and_wait()
                self._discard_pipeline_objects()
                if backoff_s > 0.0:
                    sleep(backoff_s * attempt)

        raise RuntimeError(
            f"RealSense {label} failed after {attempts} attempts: {last_error}"
        ) from last_error

    def _select_high_accuracy_preset(self, sensor: Any, visual_preset_opt: Any) -> None:
        if visual_preset_opt is None:
            return
        try:
            if hasattr(sensor, "supports") and not sensor.supports(visual_preset_opt):
                return
        except Exception:
            return

        preset_value = DEFAULT_HIGH_ACCURACY_PRESET_ID
        try:
            opt_range = sensor.get_option_range(visual_preset_opt)
            step = max(1, int(opt_range.step))
            for candidate in range(int(opt_range.min), int(opt_range.max) + 1, step):
                desc = sensor.get_option_value_description(visual_preset_opt, float(candidate))
                if isinstance(desc, str) and desc.strip().lower() == "high accuracy":
                    preset_value = float(candidate)
                    break
        except Exception:
            pass

        # Skip redundant UVC XU preset reloads (writing visual_preset while streaming
        # can fail with transient get_xu EAGAIN on D401).
        try:
            if abs(float(sensor.get_option(visual_preset_opt)) - preset_value) < 1e-6:
                return
        except Exception:
            pass

        _set_option(sensor, visual_preset_opt, preset_value)

    def _configure_ae_roi(self, depth_sensor: Any) -> None:
        roi_cls = getattr(rs, "region_of_interest", None)
        if roi_cls is None or not hasattr(depth_sensor, "as_roi_sensor"):
            return

        min_x, max_x_excl, min_y, max_y_excl = compute_roi_bounds(
            self.config.width, self.config.height, self.config.ae_roi_fraction
        )
        try:
            roi_sensor = depth_sensor.as_roi_sensor()
            if roi_sensor is None or not hasattr(roi_sensor, "set_region_of_interest"):
                return
            roi = roi_cls()
            roi.min_x, roi.max_x = int(min_x), int(max(min_x, max_x_excl - 1))
            roi.min_y, roi.max_y = int(min_y), int(max(min_y, max_y_excl - 1))
            roi_sensor.set_region_of_interest(roi)
        except Exception as exc:
            logging.warning("Unable to configure RealSense central AE ROI: %s", exc)

    def _configure_sensor_options(self, profile: Any) -> None:
        options = getattr(rs, "option", None)
        if options is None or profile is None:
            return

        try:
            device = profile.get_device()
            sensors = list(device.query_sensors())
        except Exception as exc:
            logging.warning("Unable to query RealSense sensors for option setup: %s", exc)
            return

        depth_sensor = None
        try:
            depth_sensor = device.first_depth_sensor()
        except Exception:
            pass
        if depth_sensor is None:
            depth_sensor = next(
                (s for s in sensors if callable(getattr(s, "get_depth_scale", None))),
                sensors[0] if sensors else None,
            )

        if depth_sensor is not None:
            try:
                scale = float(depth_sensor.get_depth_scale())
                if math.isfinite(scale) and scale > 0.0:
                    self.depth_scale = scale
            except Exception as exc:
                logging.warning("Unable to query RealSense depth_scale: %s", exc)

            self._select_high_accuracy_preset(depth_sensor, getattr(options, "visual_preset", None))

        target_sensors = list(sensors)
        if depth_sensor is not None and depth_sensor not in target_sensors:
            target_sensors.insert(0, depth_sensor)

        for sensor in target_sensors:
            _set_option(sensor, getattr(options, "enable_auto_white_balance", None), 0.0, clamp=True)
            if self.config.white_balance_kelvin is not None:
                _set_option(
                    sensor, getattr(options, "white_balance", None), self.config.white_balance_kelvin, clamp=True
                )

            if self.config.manual_exposure_us is not None:
                _set_option(sensor, getattr(options, "enable_auto_exposure", None), 0.0, clamp=True)
                _set_option(
                    sensor, getattr(options, "exposure", None), self.config.manual_exposure_us, clamp=True
                )
                if self.config.manual_gain is not None:
                    _set_option(
                        sensor, getattr(options, "gain", None), self.config.manual_gain, clamp=True
                    )
            else:
                _set_option(sensor, getattr(options, "enable_auto_exposure", None), 1.0, clamp=True)

        if depth_sensor is not None and self.config.manual_exposure_us is None:
            self._configure_ae_roi(depth_sensor)

    def _build_post_processing_filters(self) -> list[Any]:
        """Instantiate fresh librealsense post-processing blocks for one capture."""
        options = getattr(rs, "option", None)
        filters: list[Any] = []

        if hasattr(rs, "threshold_filter"):
            try:
                threshold = rs.threshold_filter(self.config.min_depth_m, self.config.max_depth_m)
            except TypeError:
                threshold = rs.threshold_filter()
                if options is not None:
                    _set_option(threshold, getattr(options, "min_distance", None), self.config.min_depth_m)
                    _set_option(threshold, getattr(options, "max_distance", None), self.config.max_depth_m)
            filters.append(threshold)

        has_disparity = hasattr(rs, "disparity_transform")
        if has_disparity:
            filters.append(rs.disparity_transform(True))

        for attr_name, opt_map in (
            ("spatial_filter", SPATIAL_FILTER_OPTIONS),
            ("temporal_filter", TEMPORAL_FILTER_OPTIONS),
        ):
            if hasattr(rs, attr_name):
                block = getattr(rs, attr_name)()
                if options is not None:
                    for opt_name, val in opt_map.items():
                        _set_option(block, getattr(options, opt_name, None), val)
                filters.append(block)

        if has_disparity:
            filters.append(rs.disparity_transform(False))

        return filters

    def _hardware_reset_and_wait(self) -> bool:
        context_cls = getattr(rs, "context", None)
        if context_cls is None:
            logging.warning("pyrealsense2.context unavailable; skipping hardware_reset()")
            return False

        try:
            devices = list(context_cls().query_devices())
        except Exception as exc:
            logging.warning("Unable to query RealSense devices before reset: %s", exc)
            devices = []

        if not devices:
            logging.warning("No RealSense USB device visible for hardware_reset()")
        for dev in devices:
            try:
                dev.hardware_reset()
            except Exception as exc:
                logging.warning("RealSense hardware_reset() failed: %s", exc)

        if self.config.reset_disconnect_delay_s > 0.0:
            sleep(self.config.reset_disconnect_delay_s)

        deadline = monotonic() + self.config.reset_timeout_s
        while True:
            try:
                enumerated = list(context_cls().query_devices())
                if enumerated:
                    if self.config.reset_uvc_settle_delay_s > 0.0:
                        sleep(self.config.reset_uvc_settle_delay_s)
                    # Verify uvcvideo sensor nodes are queryable before returning.
                    for dev in enumerated:
                        if hasattr(dev, "query_sensors"):
                            dev.query_sensors()
                    logging.info("RealSense device re-enumerated and sensors ready after hardware_reset()")
                    return True
            except Exception as exc:
                logging.warning("RealSense not ready yet after USB reset: %s", exc)

            if monotonic() >= deadline:
                break
            sleep(self.config.reset_poll_interval_s)

        logging.warning(
            "Timed out after %.1fs waiting for RealSense device re-enumeration",
            self.config.reset_timeout_s,
        )
        return False

    def _require_frames(self, label: str) -> Any:
        ok, frames = self.realsense_pipeline.try_wait_for_frames(self.config.frame_timeout_ms)
        if not ok or frames is None:
            raise RuntimeError(f"Timed out waiting for RealSense {label}")
        return frames

    def _align_depth_for_2d_preview(
        self, filtered_frameset: Any, filtered_depth_frame: Any
    ) -> np.ndarray:
        """Align filtered depth to color strictly for 2D depthImage.jpg visualization."""
        aligned_depth_frame = filtered_depth_frame
        if self.realsense_align is not None and filtered_frameset is not None:
            try:
                aligned = self.realsense_align.process(filtered_frameset)
                candidate = aligned.get_depth_frame() if aligned is not None else None
                if candidate:
                    aligned_depth_frame = candidate
            except Exception as exc:
                logging.warning("Falling back to native filtered depth for 2D preview alignment: %s", exc)
        return np.array(aligned_depth_frame.get_data(), copy=True)

    def _capture_filtered_frameset(self, profile: Any = None) -> CapturedFrame:
        """Flush warmup frames, apply disparity-domain filters, and materialize arrays."""
        # Wait for the first frame before setting UVC XU options so the D401 ASIC is awake.
        if self.config.warmup_frames > 0:
            self._require_frames("warmup frame")
        if profile is not None:
            self._configure_sensor_options(profile)
        for _ in range(max(0, self.config.warmup_frames - 1)):
            self._require_frames("warmup frame")

        filters = self._build_post_processing_filters()
        last_frameset = last_processed = last_depth = last_color = None

        for frame_idx in range(self.config.capture_frames):
            frames = self._require_frames(
                f"capture frame {frame_idx + 1}/{self.config.capture_frames}"
            )
            depth_candidate = frames.get_depth_frame()
            color_candidate = frames.get_color_frame()
            if not depth_candidate or not color_candidate:
                raise RuntimeError("RealSense returned incomplete frameset")

            last_frameset = frames
            last_depth = depth_candidate
            last_color = color_candidate
            processed = frames
            for proc in filters:
                processed = proc.process(processed)
            last_processed = processed

        if filters:
            filtered_frameset, filtered_depth_frame, color_frame = _unwrap_filtered_result(
                last_processed, last_frameset, last_color
            )
        else:
            filtered_frameset, filtered_depth_frame, color_frame = last_frameset, last_depth, last_color

        if not filtered_depth_frame or not color_frame:
            raise RuntimeError("RealSense post-processing produced incomplete frames")

        color_bgr = np.asanyarray(color_frame.get_data())
        if color_bgr.ndim != 3 or color_bgr.shape[2] < 3:
            raise RuntimeError(f"Unexpected RealSense color frame shape: {color_bgr.shape}")
        color_rgb = np.array(color_bgr[:, :, 2::-1], dtype=np.uint8, copy=True)

        filtered_depth_raw = np.array(filtered_depth_frame.get_data(), copy=True)
        height, width = filtered_depth_raw.shape[:2]

        # 3D pointcloud runs directly on filtered native stereo depth (no rs.align).
        # D401/D405 derives color and depth from the same left OV9782 imager, so
        # vertices_hw3 and color_rgb share exact (H, W) pixel alignment without UV mapping.
        points = self.realsense_pointcloud.calculate(filtered_depth_frame)
        vertices_hw3 = _extract_vertices_grid(points, height, width)

        aligned_depth_raw = self._align_depth_for_2d_preview(filtered_frameset, filtered_depth_frame)
        return CapturedFrame(
            vertices_hw3=vertices_hw3,
            color_rgb=color_rgb,
            filtered_depth_raw=filtered_depth_raw,
            aligned_depth_raw=aligned_depth_raw,
            depth_scale=float(self.depth_scale),
        )

    def capture_frame(self, *, max_attempts: int | None = None) -> CapturedFrame:
        """Acquire one disparity-filtered capture with automatic USB reset recovery.

        Starts the RealSense pipeline on demand, flushes warmup frames, runs the
        disparity-domain filter chain, materializes owning NumPy arrays, and stops
        the stream before returning.

        Args:
            max_attempts: Maximum capture attempts before failing. Defaults to
                ``self.config.max_capture_attempts``.

        Returns:
            Materialized ``CapturedFrame`` arrays safe to use after stream stop.

        Raises:
            RuntimeError: If all capture attempts fail.
        """
        attempts = (
            self.config.max_capture_attempts
            if max_attempts is None
            else max(1, int(max_attempts))
        )

        def _acquire() -> CapturedFrame:
            with self._streaming_session() as profile:
                return self._capture_filtered_frameset(profile=profile)

        return self._run_with_reset_retry(
            _acquire,
            max_attempts=attempts,
            label="capture",
            backoff_s=self.config.retry_backoff_s,
        )

    def _export_capture_files(self, captured: CapturedFrame) -> dict[str, str]:
        current_time = time()
        file_names = {
            "topologyMap": self._formatFileName("depth.ply", current_time),
            "depthImage": self._formatFileName("depthImage.jpg", current_time),
            "colorImage": self._formatFileName("colorImage.jpg", current_time),
        }

        self.config.data_dir.mkdir(parents=True, exist_ok=True)
        pid = os.getpid()
        staged_paths = {
            "topologyMap": self.config.data_dir / f".tmp_{pid}_cloud.ply",
            "depthImage": self.config.data_dir / f".tmp_{pid}_depth.jpg",
            "colorImage": self.config.data_dir / f".tmp_{pid}_color.jpg",
        }

        depth_rgb = colorize_depth_metric_rgb(
            captured.aligned_depth_raw,
            captured.depth_scale,
            min_depth_m=self.config.depth_viz_min_m,
            max_depth_m=self.config.depth_viz_max_m,
        )
        telemetry = compute_depth_telemetry(
            captured.filtered_depth_raw,
            depth_scale=captured.depth_scale,
            min_depth_m=self.config.min_depth_m,
            max_depth_m=self.config.max_depth_m,
            roi_fraction=self.config.ae_roi_fraction,
        )

        committed: list[Path] = []
        try:
            point_count = build_and_write_binary_ply(
                captured.vertices_hw3,
                captured.color_rgb,
                staged_paths["topologyMap"],
                min_depth_m=self.config.min_depth_m,
                max_depth_m=self.config.max_depth_m,
                bin_radius_m=self.config.bin_radius_m,
                xy_bounds_m=self.config.xy_bounds_m,
            )
            _save_rgb_jpeg(depth_rgb, staged_paths["depthImage"])
            _save_rgb_jpeg(captured.color_rgb, staged_paths["colorImage"])

            # Verify every staged artifact is non-empty before atomic commit.
            for key, tmp_path in staged_paths.items():
                if not tmp_path.is_file() or tmp_path.stat().st_size <= 0:
                    raise RuntimeError(f"RealSense staged file for {key} is empty or missing")

            for key, tmp_path in staged_paths.items():
                dest = Path(file_names[key])
                os.replace(tmp_path, dest)
                committed.append(dest)
        except Exception:
            for dest in committed:
                dest.unlink(missing_ok=True)
            raise
        finally:
            for tmp_path in staged_paths.values():
                tmp_path.unlink(missing_ok=True)

        self._record_capture_health(telemetry, point_count)
        return file_names

    def _record_capture_health(self, telemetry: DepthTelemetry, point_count: int) -> None:
        median_str = (
            f"{telemetry.median_depth_m:.3f}m"
            if telemetry.median_depth_m is not None
            else "n/a"
        )
        if telemetry.valid_roi_ratio < CAPTURE_LOW_FILL_WARNING_RATIO:
            self._consecutive_low_fill_count += 1
            logging.warning(
                "Low RealSense ROI depth fill-rate: valid_roi_ratio=%.3f (< %.2f), "
                "median_depth=%s (consecutive=%d/%d; check lens condensation, splatter, or LEDs)",
                telemetry.valid_roi_ratio,
                CAPTURE_LOW_FILL_WARNING_RATIO,
                median_str,
                self._consecutive_low_fill_count,
                self.config.chronic_low_fill_threshold,
            )
            if self._consecutive_low_fill_count >= self.config.chronic_low_fill_threshold:
                set_tag(REALSENSE_HEALTH_TAG_KEY, STATE_DEGRADED)
        else:
            self._consecutive_low_fill_count = 0
            set_tag(REALSENSE_HEALTH_TAG_KEY, STATE_HEALTHY)
            logging.info(
                "RealSense capture telemetry: valid_roi_ratio=%.3f, median_depth=%s, points=%d",
                telemetry.valid_roi_ratio,
                median_str,
                point_count,
            )

    def initialize(self) -> None:
        """Probe the RealSense camera at boot, verify options, and stop the stream."""

        def _probe() -> None:
            with self._streaming_session() as profile:
                if self.config.warmup_frames > 0:
                    self._require_frames("initial frame")
                self._configure_sensor_options(profile)

        try:
            self._run_with_reset_retry(_probe, max_attempts=2, label="initialization")
        except Exception:
            logging.error("Failed to initialize RealSense camera after reset retry.")
            self._set_initialized(False)
            set_tag(REALSENSE_HEALTH_TAG_KEY, STATE_UNHEALTHY)
            return

        logging.info(
            "Successfully initialized RealSense camera (%dx%d@%dfps, depth_scale=%.6f)!",
            self.config.width,
            self.config.height,
            self.config.fps,
            self.depth_scale,
        )
        self._set_initialized(True)
        set_tag(REALSENSE_HEALTH_TAG_KEY, STATE_HEALTHY)

    def _capture_and_export(self) -> dict[str, str]:
        try:
            captured = self.capture_frame()
        except Exception as exc:
            self._set_initialized(False)
            set_tag(REALSENSE_HEALTH_TAG_KEY, STATE_UNHEALTHY)
            logging.error("%s", exc)
            return {"error": str(exc)}

        try:
            file_names = self._export_capture_files(captured)
        except Exception as exc:
            logging.error("RealSense capture export failed: %s", exc)
            return {"error": str(exc)}

        self._set_initialized(True)
        logging.info("Captured RealSense frames successfully!")
        return file_names

    def measure(self) -> None:
        """Handle a pending CAPTURE event and reply over the controller pipe."""
        capture_event = self.getEvent("CAPTURE")
        if not capture_event.is_set():
            return

        result: dict[str, str] = {"error": "RealSense capture aborted"}
        try:
            result = self._capture_and_export()
        except Exception as exc:
            logging.error("Unexpected error in RealSense capture: %s", exc)
            result = {"error": str(exc)}
        finally:
            self._stop_pipeline_safely()
            try:
                self.controllerConnection.send(result)
            except Exception as exc:
                logging.error("Failed to send RealSense result over pipe: %s", exc)
            capture_event.clear()

    def kill(self) -> None:
        """Release the RealSense pipeline on driver shutdown."""
        self._stop_pipeline_safely()

    def _formatFileName(self, fileName: str, currentTime: float) -> str:
        """Format a timestamped media path inside ``self.config.data_dir``."""
        stem, ext = os.path.splitext(fileName)
        timestamp = strftime("%Y-%m-%d--%H-%M-%S", gmtime(currentTime))
        return str(self.config.data_dir / f"{stem}_{timestamp}{ext}")
