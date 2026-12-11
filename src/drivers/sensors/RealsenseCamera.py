"""
Will Richards, Oregon State University, 2024

Abstraction layer for the D405/D401 Intel Realsense depth camera.
"""

from __future__ import annotations

import logging
from multiprocessing import Event, Value
import os
from pathlib import Path
from time import gmtime, monotonic, sleep, strftime, time
from typing import Any, Callable

import numpy as np
from PIL import Image
import pyrealsense2 as rs

from drivers.BalenaTagReporter import (
    BalenaTagReporter,
    REALSENSE_EXTRINSICS_BACKUP_TAG_KEY,
    REALSENSE_HEALTH_TAG_KEY,
    STATE_DEGRADED,
    STATE_HEALTHY,
    STATE_UNHEALTHY,
)
from drivers.DriverBase import DriverBase
from helpers.realsense_geometry import (
    CAPTURE_LOW_FILL_WARNING_RATIO,
    DEFAULT_AE_ROI_FRACTION,
    DEFAULT_DEPTH_VIZ_MAX_M,
    DEFAULT_DEPTH_VIZ_MIN_M,
    DEFAULT_MAX_DEPTH_M,
    DEFAULT_MAX_EDGE_M,
    DEFAULT_MIN_DEPTH_M,
    ExtrinsicsCalibration,
    FloorTareResult,
    JET_LUT_RGB,
    build_and_write_binary_ply,
    colorize_depth_metric_rgb,
    compute_depth_telemetry,
    compute_roi_bounds,
    encode_extrinsics_backup_tag,
    extrinsics_path,
    fit_floor_plane_extrinsics,
    load_extrinsics,
    parse_xy_bounds_env,
    resolve_extrinsics,
    save_extrinsics_atomic,
)

DEFAULT_CAMERA_WIDTH = 848
DEFAULT_CAMERA_HEIGHT = 480
DEFAULT_CAMERA_FPS = 30
DEFAULT_WHITE_BALANCE_KELVIN = 4600.0
DEFAULT_WARMUP_FRAMES = 22
DEFAULT_CAPTURE_FRAMES = 6
DEFAULT_FRAME_TIMEOUT_MS = 5000
DEFAULT_MAX_CAPTURE_ATTEMPTS = 3
DEFAULT_RESET_DISCONNECT_DELAY_S = 2.5
DEFAULT_RESET_TIMEOUT_S = 10.0
DEFAULT_RESET_POLL_INTERVAL_S = 0.25
DEFAULT_RESET_UVC_SETTLE_DELAY_S = 0.5
DEFAULT_RETRY_BACKOFF_S = 0.5
DEFAULT_DEPTH_SCALE = 0.0001
DEFAULT_HIGH_ACCURACY_PRESET_ID = 3.0
DEFAULT_CHRONIC_LOW_FILL_THRESHOLD = 3

# Spatial / temporal filter tuning for stationary close-range compost scans.
SPATIAL_FILTER_MAGNITUDE = 2.0
SPATIAL_FILTER_SMOOTH_ALPHA = 0.5
SPATIAL_FILTER_SMOOTH_DELTA = 20.0
SPATIAL_FILTER_HOLE_FILL = 1.0

TEMPORAL_FILTER_SMOOTH_ALPHA = 0.4
TEMPORAL_FILTER_SMOOTH_DELTA = 20.0
TEMPORAL_FILTER_PERSISTENCE = 3.0

# Shared tare status codes exposed in DriverBase.data["tare_status"].
TARE_STATUS_IDLE = 0
TARE_STATUS_SUCCESS = 1
TARE_STATUS_FAILED_HEALTH = -1
TARE_STATUS_ERROR = -2

_JET_LUT_RGB = JET_LUT_RGB


def _parse_optional_float_env(name: str, default: float | None = None) -> float | None:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError:
        logging.warning("Invalid float for %s=%r; using default %r", name, raw, default)
        return default


def _parse_optional_int_env(name: str, default: int) -> int:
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


def _save_rgb_jpeg(rgb_image: np.ndarray, output_path: str | Path) -> None:
    Image.fromarray(np.ascontiguousarray(rgb_image), mode="RGB").save(
        output_path, format="JPEG", quality=95
    )


def _extract_vertices_grid(points: Any, height: int, width: int) -> np.ndarray:
    """
    Convert pyrealsense2 ``points.get_vertices()`` (structured (f0, f1, f2) buffer
    or plain float array) into an (H, W, 3) float64 vertex array in meters.
    """
    raw = np.asanyarray(points.get_vertices())
    if raw.dtype.names:
        verts = raw.view(np.float32).reshape(height, width, 3)
    elif raw.ndim == 3 and raw.shape == (height, width, 3):
        verts = raw
    else:
        verts = raw.reshape(height, width, 3)
    return np.asarray(verts, dtype=np.float64)


def _set_processing_option(block: Any, option: Any, value: float) -> None:
    if block is None or option is None:
        return
    set_opt = getattr(block, "set_option", None)
    if not callable(set_opt):
        return
    supports_fn = getattr(block, "supports", None)
    if callable(supports_fn):
        try:
            if not supports_fn(option):
                return
        except Exception:
            return
    try:
        set_opt(option, float(value))
    except Exception as exc:
        logging.warning("Unable to set RealSense filter option %s=%s: %s", option, value, exc)


class RealsenseCam(DriverBase):
    """
    Intel RealSense D401/D405 on-demand capture driver with disparity-domain
    spatial/temporal filtering, rigid SE(3) floor-leveled binary PLY export,
    metric depth visualization, atomic staging, and health telemetry.
    """

    def __init__(
        self,
        controllerPipe,
        width: int | None = None,
        height: int | None = None,
        fps: int = DEFAULT_CAMERA_FPS,
        *,
        data_dir: str | Path = "../data",
        warmup_frames: int = DEFAULT_WARMUP_FRAMES,
        capture_frames: int = DEFAULT_CAPTURE_FRAMES,
        frame_timeout_ms: int = DEFAULT_FRAME_TIMEOUT_MS,
        max_capture_attempts: int = DEFAULT_MAX_CAPTURE_ATTEMPTS,
        white_balance_kelvin: float | None = None,
        manual_exposure_us: float | None = None,
        manual_gain: float | None = None,
        min_depth_m: float = DEFAULT_MIN_DEPTH_M,
        max_depth_m: float = DEFAULT_MAX_DEPTH_M,
        depth_viz_min_m: float = DEFAULT_DEPTH_VIZ_MIN_M,
        depth_viz_max_m: float = DEFAULT_DEPTH_VIZ_MAX_M,
        max_edge_m: float = DEFAULT_MAX_EDGE_M,
        ae_roi_fraction: float = DEFAULT_AE_ROI_FRACTION,
        bin_radius_m: float | None = None,
        xy_bounds_m: tuple[float, float, float, float] | None = None,
        reset_disconnect_delay_s: float = DEFAULT_RESET_DISCONNECT_DELAY_S,
        reset_timeout_s: float = DEFAULT_RESET_TIMEOUT_S,
        reset_poll_interval_s: float = DEFAULT_RESET_POLL_INTERVAL_S,
        reset_uvc_settle_delay_s: float = DEFAULT_RESET_UVC_SETTLE_DELAY_S,
        retry_backoff_s: float = DEFAULT_RETRY_BACKOFF_S,
        chronic_low_fill_threshold: int = DEFAULT_CHRONIC_LOW_FILL_THRESHOLD,
        health_reporter_factory: Callable[[], BalenaTagReporter | None] | None = None,
        backup_reporter_factory: Callable[[], BalenaTagReporter | None] | None = None,
        allow_balena_extrinsics_fallback: bool = True,
    ):
        super().__init__("Realsense")

        self.loopTime = 0.15
        self.framerate = int(fps)
        self.camera_width = (
            int(width)
            if width is not None
            else _parse_optional_int_env("REALSENSE_WIDTH", DEFAULT_CAMERA_WIDTH)
        )
        self.camera_height = (
            int(height)
            if height is not None
            else _parse_optional_int_env("REALSENSE_HEIGHT", DEFAULT_CAMERA_HEIGHT)
        )

        self.data_dir = Path(data_dir)
        self.warmup_frames = max(0, int(warmup_frames))
        self.capture_frames = max(1, int(capture_frames))
        self.frame_timeout_ms = int(frame_timeout_ms)
        self.max_capture_attempts = max(1, int(max_capture_attempts))
        self.white_balance_kelvin = (
            float(white_balance_kelvin)
            if white_balance_kelvin is not None
            else _parse_optional_float_env(
                "REALSENSE_WHITE_BALANCE_KELVIN", DEFAULT_WHITE_BALANCE_KELVIN
            )
        )
        self.manual_exposure_us = (
            float(manual_exposure_us)
            if manual_exposure_us is not None
            else _parse_optional_float_env("REALSENSE_EXPOSURE_US", None)
        )
        self.manual_gain = (
            float(manual_gain)
            if manual_gain is not None
            else _parse_optional_float_env("REALSENSE_GAIN", None)
        )

        self.min_depth_m = float(min_depth_m)
        self.max_depth_m = float(max_depth_m)
        self.depth_viz_min_m = float(depth_viz_min_m)
        self.depth_viz_max_m = float(depth_viz_max_m)
        self.max_edge_m = float(max_edge_m)
        self.ae_roi_fraction = float(ae_roi_fraction)

        parsed_radius = (
            float(bin_radius_m)
            if bin_radius_m is not None
            else _parse_optional_float_env("REALSENSE_BIN_RADIUS_M", None)
        )
        self.bin_radius_m = (
            parsed_radius if (parsed_radius is not None and parsed_radius > 0.0) else None
        )
        self.xy_bounds_m = (
            xy_bounds_m
            if xy_bounds_m is not None
            else parse_xy_bounds_env(os.environ.get("REALSENSE_XY_BOUNDS_M"))
        )

        self.reset_disconnect_delay_s = max(0.0, float(reset_disconnect_delay_s))
        self.reset_timeout_s = max(0.0, float(reset_timeout_s))
        self.reset_poll_interval_s = max(0.01, float(reset_poll_interval_s))
        self.reset_uvc_settle_delay_s = max(0.0, float(reset_uvc_settle_delay_s))
        self.retry_backoff_s = max(0.0, float(retry_backoff_s))
        self.chronic_low_fill_threshold = max(1, int(chronic_low_fill_threshold))

        # Realsense runtime objects (lazily initialized inside child process).
        self.realsense_pipeline = None
        self.realsense_config = None
        self.realsense_pointcloud = None
        self.realsense_align = None
        self.realsense_profile = None
        self._pipeline_active = False
        self.depth_scale = DEFAULT_DEPTH_SCALE

        # Calibration & health state.
        self.extrinsics: ExtrinsicsCalibration | None = None
        self._extrinsics_mtime_ns: int | None = None
        self._consecutive_low_fill_count = 0
        self._allow_balena_extrinsics_fallback = bool(allow_balena_extrinsics_fallback)

        # Reporter factories are invoked inside initialize(), never in __init__(),
        # so multiprocessing worker startup never inherits live background threads.
        self._health_reporter_factory = health_reporter_factory
        self._backup_reporter_factory = backup_reporter_factory
        self.health_reporter: BalenaTagReporter | None = None
        self.backup_reporter: BalenaTagReporter | None = None
        self._reporters_initialized = False

        self.controllerConnection = controllerPipe

        # Events handled by measure().
        self.events = {
            "CAPTURE": Event(),
            "TARE_EXTRINSICS": Event(),
        }

    def createDataDict(self):
        self.data = {
            "initialized": Value("i", 0),
            "valid_roi_ratio": Value("d", 0.0),
            "median_depth_m": Value("d", 0.0),
            "extrinsics_calibrated": Value("i", 0),
            "tare_status": Value("i", TARE_STATUS_IDLE),
            "tare_floor_distance_m": Value("d", 0.0),
            "tare_tilt_deg": Value("d", 0.0),
            "tare_valid_roi_ratio": Value("d", 0.0),
            "tare_inlier_ratio": Value("d", 0.0),
            "tare_plane_rms_mm": Value("d", 0.0),
        }
        return self.data

    def _set_shared_value(self, key: str, value: int | float) -> None:
        if getattr(self, "data", None) and key in self.data:
            self.data[key].value = value

    def _set_initialized(self, flag: bool) -> None:
        self.initialized = bool(flag)
        self._set_shared_value("initialized", 1 if flag else 0)

    def _ensure_reporters(self) -> None:
        if self._reporters_initialized:
            return
        self._reporters_initialized = True
        if self._health_reporter_factory is not None:
            self.health_reporter = self._health_reporter_factory()
        else:
            self.health_reporter = BalenaTagReporter.from_environment(
                tag_key=REALSENSE_HEALTH_TAG_KEY,
                warn_on_missing=False,
            )

        if self._backup_reporter_factory is not None:
            self.backup_reporter = self._backup_reporter_factory()
        else:
            self.backup_reporter = BalenaTagReporter.from_environment(
                tag_key=REALSENSE_EXTRINSICS_BACKUP_TAG_KEY,
                warn_on_missing=False,
            )

    def _report_health(self, state: str) -> None:
        if self.health_reporter is not None:
            self.health_reporter.set_state(state)

    def _report_extrinsics_backup(self, calibration: ExtrinsicsCalibration) -> None:
        if self.backup_reporter is not None:
            self.backup_reporter.set_state(encode_extrinsics_backup_tag(calibration))

    def _load_or_refresh_extrinsics(self, *, allow_balena_fallback: bool = False) -> ExtrinsicsCalibration | None:
        cal_file = extrinsics_path(self.data_dir)
        try:
            stat = cal_file.stat()
            mtime_ns = stat.st_mtime_ns
        except OSError:
            mtime_ns = None

        if mtime_ns is not None:
            if self.extrinsics is not None and self._extrinsics_mtime_ns == mtime_ns:
                return self.extrinsics
            loaded = load_extrinsics(cal_file)
            self.extrinsics = loaded
            self._extrinsics_mtime_ns = mtime_ns if loaded is not None else None
            self._set_shared_value("extrinsics_calibrated", 1 if loaded is not None else 0)
            return loaded

        if allow_balena_fallback and self._allow_balena_extrinsics_fallback:
            resolved = resolve_extrinsics(
                self.data_dir,
                allow_balena_fallback=True,
            )
            self.extrinsics = resolved
            try:
                self._extrinsics_mtime_ns = cal_file.stat().st_mtime_ns if resolved else None
            except OSError:
                self._extrinsics_mtime_ns = None
            self._set_shared_value("extrinsics_calibrated", 1 if resolved is not None else 0)
            return resolved

        self.extrinsics = None
        self._extrinsics_mtime_ns = None
        self._set_shared_value("extrinsics_calibrated", 0)
        return None

    def _ensure_pipeline_objects(self) -> None:
        if self.realsense_pipeline is None:
            self.realsense_pipeline = rs.pipeline()
        if self.realsense_config is None and hasattr(rs, "config"):
            config = rs.config()
            config.enable_stream(
                rs.stream.color,
                self.camera_width,
                self.camera_height,
                rs.format.bgr8,
                self.framerate,
            )
            config.enable_stream(
                rs.stream.depth,
                self.camera_width,
                self.camera_height,
                rs.format.z16,
                self.framerate,
            )
            self.realsense_config = config
        if self.realsense_pointcloud is None and hasattr(rs, "pointcloud"):
            self.realsense_pointcloud = rs.pointcloud()
        if self.realsense_align is None and hasattr(rs, "align"):
            self.realsense_align = rs.align(rs.stream.color)

    def _discard_pipeline_objects(self) -> None:
        if hasattr(rs, "pipeline"):
            self.realsense_pipeline = None
            self.realsense_config = None
            self.realsense_align = None
            self.realsense_pointcloud = None
        self.realsense_profile = None

    def _start_pipeline(self):
        if self.realsense_config is not None:
            profile = self.realsense_pipeline.start(self.realsense_config)
        else:
            profile = self.realsense_pipeline.start()
        self.realsense_profile = profile
        self._pipeline_active = True
        return profile

    def _stop_pipeline_safely(self) -> None:
        if self.realsense_pipeline is not None and self._pipeline_active:
            try:
                self.realsense_pipeline.stop()
            except Exception as exc:
                logging.warning("Ignoring error while stopping RealSense pipeline: %s", exc)
        self._pipeline_active = False
        self.realsense_profile = None

    def _set_sensor_option(self, sensor, option, value: float) -> None:
        if option is None:
            return
        supports_fn = getattr(sensor, "supports", None)
        if callable(supports_fn):
            try:
                if not supports_fn(option):
                    return
            except Exception:
                return

        clamped = float(value)
        range_fn = getattr(sensor, "get_option_range", None)
        if callable(range_fn):
            try:
                opt_range = range_fn(option)
                min_val = getattr(opt_range, "min", None)
                max_val = getattr(opt_range, "max", None)
                if isinstance(min_val, (int, float)) and isinstance(max_val, (int, float)):
                    clamped = max(float(min_val), min(float(max_val), clamped))
            except Exception:
                pass

        sensor.set_option(option, clamped)

    def _select_high_accuracy_preset(self, sensor, visual_preset_opt) -> None:
        if visual_preset_opt is None:
            return
        supports_fn = getattr(sensor, "supports", None)
        if callable(supports_fn):
            try:
                if not supports_fn(visual_preset_opt):
                    return
            except Exception:
                return

        preset_value = DEFAULT_HIGH_ACCURACY_PRESET_ID
        range_fn = getattr(sensor, "get_option_range", None)
        desc_fn = getattr(sensor, "get_option_value_description", None)
        if callable(range_fn) and callable(desc_fn):
            try:
                opt_range = range_fn(visual_preset_opt)
                min_v = int(getattr(opt_range, "min", 0))
                max_v = int(getattr(opt_range, "max", 5))
                step_v = max(1, int(getattr(opt_range, "step", 1)))
                for candidate in range(min_v, max_v + 1, step_v):
                    desc = desc_fn(visual_preset_opt, float(candidate))
                    if isinstance(desc, str) and desc.strip().lower() == "high accuracy":
                        preset_value = float(candidate)
                        break
            except Exception:
                pass

        # Skip redundant UVC XU preset reloads (writing visual_preset while streaming
        # can fail with transient get_xu EAGAIN on D401).
        get_opt_fn = getattr(sensor, "get_option", None)
        if callable(get_opt_fn):
            try:
                current_val = float(get_opt_fn(visual_preset_opt))
                if abs(current_val - preset_value) < 1e-6:
                    return
            except Exception:
                pass

        try:
            self._set_sensor_option(sensor, visual_preset_opt, preset_value)
        except Exception as exc:
            logging.warning(
                "Unable to set RealSense visual_preset=%.1f (continuing with active preset): %s",
                preset_value,
                exc,
            )

    def _configure_ae_roi(self, depth_sensor) -> None:
        as_roi_fn = getattr(depth_sensor, "as_roi_sensor", None)
        roi_cls = getattr(rs, "region_of_interest", None)
        if not callable(as_roi_fn) or roi_cls is None:
            return

        min_x, max_x_excl, min_y, max_y_excl = compute_roi_bounds(
            self.camera_width, self.camera_height, self.ae_roi_fraction
        )
        try:
            roi_sensor = as_roi_fn()
            if roi_sensor is None or not hasattr(roi_sensor, "set_region_of_interest"):
                return
            roi = roi_cls()
            roi.min_x = int(min_x)
            roi.max_x = int(max(min_x, max_x_excl - 1))
            roi.min_y = int(min_y)
            roi.max_y = int(max(min_y, max_y_excl - 1))
            roi_sensor.set_region_of_interest(roi)
        except Exception as exc:
            logging.warning("Unable to configure RealSense central AE ROI: %s", exc)

    def _get_primary_depth_sensor(self, device, sensors) -> Any | None:
        first_depth_fn = getattr(device, "first_depth_sensor", None)
        if callable(first_depth_fn):
            try:
                depth_sensor = first_depth_fn()
                if depth_sensor is not None:
                    return depth_sensor
            except Exception as exc:
                logging.debug("first_depth_sensor() unavailable: %s", exc)

        for sensor in sensors:
            if callable(getattr(sensor, "get_depth_scale", None)):
                return sensor
        return sensors[0] if sensors else None

    def _configure_sensor_options(self, profile) -> None:
        options = getattr(rs, "option", None)
        if options is None or profile is None:
            return

        try:
            device = profile.get_device()
            sensors = list(device.query_sensors())
        except Exception as exc:
            logging.warning("Unable to query RealSense sensors for option setup: %s", exc)
            return

        depth_sensor = self._get_primary_depth_sensor(device, sensors)
        if depth_sensor is not None:
            get_scale_fn = getattr(depth_sensor, "get_depth_scale", None)
            if callable(get_scale_fn):
                try:
                    scale = float(get_scale_fn())
                    if np.isfinite(scale) and scale > 0.0:
                        self.depth_scale = scale
                except Exception as exc:
                    logging.warning("Unable to query RealSense depth_scale: %s", exc)

            visual_preset_opt = getattr(options, "visual_preset", None)
            self._select_high_accuracy_preset(depth_sensor, visual_preset_opt)

        awb_opt = getattr(options, "enable_auto_white_balance", None)
        wb_opt = getattr(options, "white_balance", None)
        ae_opt = getattr(options, "enable_auto_exposure", None)
        exposure_opt = getattr(options, "exposure", None)
        gain_opt = getattr(options, "gain", None)

        target_sensors = list(sensors)
        if depth_sensor is not None and depth_sensor not in target_sensors:
            target_sensors.insert(0, depth_sensor)

        for sensor in target_sensors:
            self._set_sensor_option(sensor, awb_opt, 0.0)
            if self.white_balance_kelvin is not None:
                self._set_sensor_option(sensor, wb_opt, self.white_balance_kelvin)

            if self.manual_exposure_us is not None:
                self._set_sensor_option(sensor, ae_opt, 0.0)
                self._set_sensor_option(sensor, exposure_opt, self.manual_exposure_us)
                if self.manual_gain is not None:
                    self._set_sensor_option(sensor, gain_opt, self.manual_gain)
            else:
                self._set_sensor_option(sensor, ae_opt, 1.0)

        if depth_sensor is not None and self.manual_exposure_us is None:
            self._configure_ae_roi(depth_sensor)

    def _build_post_processing_filters(self) -> list[Any]:
        """
        Instantiate fresh librealsense post-processing blocks per capture so
        temporal filter history never bleeds across separate lid closures.
        """
        options = getattr(rs, "option", None)
        filters: list[Any] = []

        threshold_cls = getattr(rs, "threshold_filter", None)
        if callable(threshold_cls):
            try:
                threshold = threshold_cls(self.min_depth_m, self.max_depth_m)
            except TypeError:
                threshold = threshold_cls()
                if options is not None:
                    _set_processing_option(
                        threshold, getattr(options, "min_distance", None), self.min_depth_m
                    )
                    _set_processing_option(
                        threshold, getattr(options, "max_distance", None), self.max_depth_m
                    )
            filters.append(threshold)

        disparity_cls = getattr(rs, "disparity_transform", None)
        spatial_cls = getattr(rs, "spatial_filter", None)
        temporal_cls = getattr(rs, "temporal_filter", None)

        if callable(disparity_cls):
            filters.append(disparity_cls(True))

        if callable(spatial_cls):
            spatial = spatial_cls()
            if options is not None:
                _set_processing_option(
                    spatial, getattr(options, "filter_magnitude", None), SPATIAL_FILTER_MAGNITUDE
                )
                _set_processing_option(
                    spatial,
                    getattr(options, "filter_smooth_alpha", None),
                    SPATIAL_FILTER_SMOOTH_ALPHA,
                )
                _set_processing_option(
                    spatial,
                    getattr(options, "filter_smooth_delta", None),
                    SPATIAL_FILTER_SMOOTH_DELTA,
                )
                _set_processing_option(
                    spatial, getattr(options, "holes_fill", None), SPATIAL_FILTER_HOLE_FILL
                )
            filters.append(spatial)

        if callable(temporal_cls):
            temporal = temporal_cls()
            if options is not None:
                _set_processing_option(
                    temporal,
                    getattr(options, "filter_smooth_alpha", None),
                    TEMPORAL_FILTER_SMOOTH_ALPHA,
                )
                _set_processing_option(
                    temporal,
                    getattr(options, "filter_smooth_delta", None),
                    TEMPORAL_FILTER_SMOOTH_DELTA,
                )
                _set_processing_option(
                    temporal,
                    getattr(options, "holes_fill", None),
                    TEMPORAL_FILTER_PERSISTENCE,
                )
            filters.append(temporal)

        if callable(disparity_cls):
            filters.append(disparity_cls(False))

        return filters

    @staticmethod
    def _apply_filters_to_frame(frame: Any, filters: list[Any]) -> Any:
        filtered = frame
        for proc in filters:
            filtered = proc.process(filtered)
        return filtered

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
        else:
            for dev in devices:
                try:
                    dev.hardware_reset()
                except Exception as exc:
                    logging.warning("RealSense hardware_reset() failed: %s", exc)

        if self.reset_disconnect_delay_s > 0:
            sleep(self.reset_disconnect_delay_s)

        deadline = monotonic() + self.reset_timeout_s
        while True:
            try:
                enumerated = list(context_cls().query_devices())
                if len(enumerated) > 0:
                    if self.reset_uvc_settle_delay_s > 0:
                        sleep(self.reset_uvc_settle_delay_s)
                    # Verify uvcvideo sensor nodes are queryable before returning.
                    sensors_ready = True
                    for dev in enumerated:
                        query_sensors_fn = getattr(dev, "query_sensors", None)
                        if callable(query_sensors_fn):
                            try:
                                query_sensors_fn()
                            except Exception as sensor_exc:
                                logging.warning(
                                    "RealSense sensors not ready yet after USB reset: %s",
                                    sensor_exc,
                                )
                                sensors_ready = False
                                break
                    if sensors_ready:
                        logging.info("RealSense device re-enumerated and sensors ready after hardware_reset()")
                        return True
            except Exception as exc:
                logging.warning("Error polling RealSense devices after reset: %s", exc)

            if monotonic() >= deadline:
                break
            sleep(self.reset_poll_interval_s)

        logging.warning(
            "Timed out after %.1fs waiting for RealSense device re-enumeration",
            self.reset_timeout_s,
        )
        return False

    def _wait_for_frames(self):
        return self.realsense_pipeline.try_wait_for_frames(self.frame_timeout_ms)

    def _capture_filtered_frameset(
        self, profile: Any = None
    ) -> tuple[Any, Any, Any, np.ndarray, np.ndarray]:
        """
        Flush warmup frames, configure D401/D405 UVC XU options after the first
        frame arrives (so the ASIC is awake and does not stall on get_xu), then
        accumulate ``capture_frames`` consecutive framesets through a fresh
        disparity-domain filter chain before alignment.
        """
        configured = False
        for warmup_idx in range(self.warmup_frames):
            ok, _ = self._wait_for_frames()
            if not ok:
                raise RuntimeError("Timed out waiting for RealSense warmup frame")
            if warmup_idx == 0 and profile is not None:
                self._configure_sensor_options(profile)
                configured = True

        if not configured and profile is not None:
            self._configure_sensor_options(profile)

        filters = self._build_post_processing_filters()
        last_frameset = None
        filtered_frameset = None
        filtered_depth_frame = None
        color_frame = None

        for frame_idx in range(self.capture_frames):
            ok, frames = self._wait_for_frames()
            if not ok or frames is None:
                raise RuntimeError(
                    f"Timed out waiting for RealSense capture frame {frame_idx + 1}/{self.capture_frames}"
                )
            depth_candidate = frames.get_depth_frame()
            color_candidate = frames.get_color_frame()
            if not depth_candidate or not color_candidate:
                raise RuntimeError("RealSense returned incomplete frameset")

            last_frameset = frames
            color_frame = color_candidate

            if filters:
                # Pass the composite frameset so filters preserve the color stream
                # and 2D rs.align can run AFTER filtering. pyrealsense2 returns a
                # generic rs.frame wrapper whose is_frameset() is True and must be
                # cast back via as_frameset() before calling get_depth_frame().
                processed = self._apply_filters_to_frame(frames, filters)
                if not hasattr(processed, "get_depth_frame"):
                    is_frameset_fn = getattr(processed, "is_frameset", None)
                    if callable(is_frameset_fn) and is_frameset_fn() is True:
                        processed = processed.as_frameset()
                if hasattr(processed, "get_depth_frame"):
                    filtered_frameset = processed
                    filtered_depth_frame = processed.get_depth_frame()
                    maybe_color = processed.get_color_frame()
                    if maybe_color:
                        color_frame = maybe_color
                else:
                    filtered_frameset = None
                    as_depth = getattr(processed, "as_depth_frame", None)
                    filtered_depth_frame = as_depth() if callable(as_depth) else processed
            else:
                filtered_frameset = frames
                filtered_depth_frame = depth_candidate

        if not filtered_depth_frame or not color_frame:
            raise RuntimeError("RealSense post-processing produced incomplete frames")

        color_bgr = np.asanyarray(color_frame.get_data())
        if color_bgr.ndim != 3 or color_bgr.shape[2] < 3:
            raise RuntimeError(f"Unexpected RealSense color frame shape: {color_bgr.shape}")
        color_rgb = np.ascontiguousarray(color_bgr[:, :, 2::-1])

        depth_raw = np.asanyarray(filtered_depth_frame.get_data())
        height, width = depth_raw.shape[:2]

        # 3D pointcloud runs directly on filtered native stereo depth (no rs.align!).
        self.realsense_pointcloud.map_to(color_frame)
        points = self.realsense_pointcloud.calculate(filtered_depth_frame)
        vertices_hw3 = _extract_vertices_grid(points, height, width)

        return (
            filtered_frameset if filtered_frameset is not None else last_frameset,
            filtered_depth_frame,
            color_frame,
            vertices_hw3,
            color_rgb,
        )

    def _align_depth_for_2d_preview(self, filtered_frameset, filtered_depth_frame) -> np.ndarray:
        """Align filtered depth to color strictly for 2D depthImage.jpg visualization."""
        aligned_depth_frame = filtered_depth_frame
        if self.realsense_align is not None and filtered_frameset is not None:
            try:
                aligned = self.realsense_align.process(filtered_frameset)
                candidate = aligned.get_depth_frame() if aligned is not None else None
                if candidate:
                    aligned_depth_frame = candidate
            except Exception as exc:
                logging.warning(
                    "Falling back to native filtered depth for 2D preview alignment: %s", exc
                )
        return np.asanyarray(aligned_depth_frame.get_data())

    def _export_capture_files(
        self,
        filtered_frameset,
        filtered_depth_frame,
        vertices_hw3: np.ndarray,
        color_rgb: np.ndarray,
    ) -> dict[str, str]:
        current_time = time()
        file_names = {
            "topologyMap": self._formatFileName("depth.ply", current_time),
            "depthImage": self._formatFileName("depthImage.jpg", current_time),
            "colorImage": self._formatFileName("colorImage.jpg", current_time),
        }

        self.data_dir.mkdir(parents=True, exist_ok=True)
        pid = os.getpid()
        staged_paths = {
            "topologyMap": self.data_dir / f".tmp_{pid}_mesh.ply",
            "depthImage": self.data_dir / f".tmp_{pid}_depth.jpg",
            "colorImage": self.data_dir / f".tmp_{pid}_color.jpg",
        }

        extrinsics = self._load_or_refresh_extrinsics(allow_balena_fallback=False)
        aligned_depth_raw = self._align_depth_for_2d_preview(
            filtered_frameset, filtered_depth_frame
        )
        depth_rgb = colorize_depth_metric_rgb(
            aligned_depth_raw,
            self.depth_scale,
            min_depth_m=self.depth_viz_min_m,
            max_depth_m=self.depth_viz_max_m,
        )

        # Compute ROI fill-rate & median range health metrics on filtered depth.
        filtered_depth_m = np.asanyarray(filtered_depth_frame.get_data(), dtype=np.float64) * float(
            self.depth_scale
        )
        telemetry = compute_depth_telemetry(
            filtered_depth_m,
            min_depth_m=self.min_depth_m,
            max_depth_m=self.max_depth_m,
            roi_fraction=self.ae_roi_fraction,
        )
        self._set_shared_value("valid_roi_ratio", telemetry.valid_roi_ratio)
        self._set_shared_value(
            "median_depth_m",
            telemetry.median_depth_m if telemetry.median_depth_m is not None else 0.0,
        )

        try:
            mesh_stats = build_and_write_binary_ply(
                vertices_hw3,
                color_rgb,
                staged_paths["topologyMap"],
                min_depth_m=self.min_depth_m,
                max_depth_m=self.max_depth_m,
                max_edge_m=self.max_edge_m,
                extrinsics=extrinsics,
                bin_radius_m=self.bin_radius_m,
                xy_bounds_m=self.xy_bounds_m,
            )
            _save_rgb_jpeg(depth_rgb, staged_paths["depthImage"])
            _save_rgb_jpeg(color_rgb, staged_paths["colorImage"])

            # Verify every staged artifact is non-empty before atomic commit.
            for key, tmp_path in staged_paths.items():
                if not tmp_path.is_file() or tmp_path.stat().st_size <= 0:
                    raise RuntimeError(f"RealSense staged file for {key} is empty or missing")

            for key, tmp_path in staged_paths.items():
                os.replace(tmp_path, file_names[key])
        finally:
            for tmp_path in staged_paths.values():
                tmp_path.unlink(missing_ok=True)

        self._record_capture_health(telemetry, mesh_stats)
        return file_names

    def _record_capture_health(self, telemetry, mesh_stats) -> None:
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
                self.chronic_low_fill_threshold,
            )
            if self._consecutive_low_fill_count >= self.chronic_low_fill_threshold:
                self._report_health(STATE_DEGRADED)
        else:
            self._consecutive_low_fill_count = 0
            self._report_health(STATE_HEALTHY)
            logging.info(
                "RealSense capture telemetry: valid_roi_ratio=%.3f, median_depth=%s, "
                "vertices=%d, faces=%d, extrinsics=%s",
                telemetry.valid_roi_ratio,
                median_str,
                mesh_stats.vertex_count,
                mesh_stats.face_count,
                "calibrated" if mesh_stats.used_extrinsics else "median-fallback",
            )

    """
    Probe the RealSense camera at boot, verify options, load extrinsics, and
    immediately stop the pipeline so the D401 stays idle between scans.
    """

    def initialize(self):
        self._ensure_reporters()
        self._load_or_refresh_extrinsics(allow_balena_fallback=True)

        for attempt in range(1, 3):
            try:
                self._ensure_pipeline_objects()
                profile = self._start_pipeline()
                # Wait for one frame when streaming on hardware so D401/D405 UVC XU
                # controls (visual_preset / AE ROI) do not race sensor spin-up.
                if self.warmup_frames > 0:
                    try:
                        res = self._wait_for_frames()
                        if isinstance(res, tuple) and len(res) == 2 and not res[0]:
                            raise RuntimeError("Timed out waiting for initial RealSense frame")
                    except TypeError:
                        pass
                self._configure_sensor_options(profile)
                self._stop_pipeline_safely()
                logging.info(
                    "Successfully initialized RealSense camera (%dx%d@%dfps, depth_scale=%.6f, extrinsics=%s)!",
                    self.camera_width,
                    self.camera_height,
                    self.framerate,
                    self.depth_scale,
                    "loaded" if self.extrinsics is not None else "uncalibrated",
                )
                self._set_initialized(True)
                self._report_health(STATE_HEALTHY)
                return
            except Exception as exc:
                self._stop_pipeline_safely()
                logging.warning(
                    "RealSense initialization attempt %d/2 failed: %s", attempt, exc
                )
                if attempt == 1:
                    self._hardware_reset_and_wait()
                    self._discard_pipeline_objects()

        logging.error("Failed to initialize RealSense camera after reset retry.")
        self._set_initialized(False)
        self._report_health(STATE_UNHEALTHY)

    def _capture_with_recovery(self) -> dict[str, str]:
        last_error: Exception | None = None

        for attempt in range(1, self.max_capture_attempts + 1):
            try:
                self._ensure_pipeline_objects()
                profile = self._start_pipeline()

                (
                    filtered_frameset,
                    filtered_depth_frame,
                    _color_frame,
                    vertices_hw3,
                    color_rgb,
                ) = self._capture_filtered_frameset(profile=profile)

                file_names = self._export_capture_files(
                    filtered_frameset,
                    filtered_depth_frame,
                    vertices_hw3,
                    color_rgb,
                )
                self._set_initialized(True)
                logging.info("Captured RealSense frames successfully!")
                return file_names
            except Exception as exc:
                last_error = exc
                logging.warning(
                    "RealSense capture attempt %d/%d failed: %s",
                    attempt,
                    self.max_capture_attempts,
                    exc,
                )
            finally:
                self._stop_pipeline_safely()

            if attempt < self.max_capture_attempts:
                self._hardware_reset_and_wait()
                self._discard_pipeline_objects()
                if self.retry_backoff_s > 0:
                    sleep(self.retry_backoff_s * attempt)

        self._set_initialized(False)
        self._report_health(STATE_UNHEALTHY)
        logging.error(
            "RealSense capture failed after %d attempts: %s",
            self.max_capture_attempts,
            last_error,
        )
        return {"error": str(last_error) if last_error is not None else "capture failed"}

    def capture_floor_tare(self, *, save: bool = True) -> FloorTareResult:
        """
        Execute one 6-frame filtered capture on an empty bin, fit the SE(3)
        floor plane via RANSAC + SVD, evaluate the 4-metric bare-floor health
        gate, and (when ``save=True`` and all checks pass) atomically persist
        ``realsense_extrinsics.json`` and mirror the compact backup tag.
        """
        self._ensure_reporters()
        try:
            self._ensure_pipeline_objects()
            profile = self._start_pipeline()
            (
                _filtered_frameset,
                _filtered_depth_frame,
                _color_frame,
                vertices_hw3,
                _color_rgb,
            ) = self._capture_filtered_frameset(profile=profile)
        finally:
            self._stop_pipeline_safely()

        result = fit_floor_plane_extrinsics(
            vertices_hw3,
            min_depth_m=self.min_depth_m,
            max_depth_m=self.max_depth_m,
        )

        self._set_shared_value("tare_floor_distance_m", result.floor_distance_m)
        self._set_shared_value("tare_tilt_deg", result.tilt_deg)
        self._set_shared_value("tare_valid_roi_ratio", result.valid_roi_ratio)
        self._set_shared_value("tare_inlier_ratio", result.inlier_ratio)
        self._set_shared_value(
            "tare_plane_rms_mm",
            result.plane_rms_mm if np.isfinite(result.plane_rms_mm) else -1.0,
        )

        if result.passed and result.calibration is not None:
            if save:
                cal_file = save_extrinsics_atomic(
                    result.calibration, extrinsics_path(self.data_dir)
                )
                self.extrinsics = result.calibration
                try:
                    self._extrinsics_mtime_ns = cal_file.stat().st_mtime_ns
                except OSError:
                    self._extrinsics_mtime_ns = None
                self._set_shared_value("extrinsics_calibrated", 1)
                self._report_extrinsics_backup(result.calibration)
                logging.info(
                    "Saved RealSense extrinsic floor calibration to %s "
                    "(floor_distance_m=%.4f, tilt_deg=%.2f, valid_roi_ratio=%.3f, "
                    "inlier_ratio=%.3f, plane_rms_mm=%.2f)",
                    cal_file,
                    result.floor_distance_m,
                    result.tilt_deg,
                    result.valid_roi_ratio,
                    result.inlier_ratio,
                    result.plane_rms_mm,
                )
            self._set_shared_value("tare_status", TARE_STATUS_SUCCESS)
        else:
            self._set_shared_value("tare_status", TARE_STATUS_FAILED_HEALTH)
            logging.warning(
                "RealSense extrinsic floor tare FAILED health gate: %s",
                "; ".join(result.failure_reasons) or "unknown failure",
            )

        return result

    """
    Check for CAPTURE or explicit TARE_EXTRINSICS events each cycle.
    """

    def measure(self) -> None:
        tare_event = self.getEvent("TARE_EXTRINSICS")
        if tare_event.is_set():
            try:
                self.capture_floor_tare(save=True)
            except Exception as exc:
                self._set_shared_value("tare_status", TARE_STATUS_ERROR)
                logging.error("Unexpected error in RealSense floor tare: %s", exc)
            finally:
                self._stop_pipeline_safely()
                tare_event.clear()

        capture_event = self.getEvent("CAPTURE")
        if not capture_event.is_set():
            return

        result: dict[str, str] = {"error": "RealSense capture aborted"}
        try:
            result = self._capture_with_recovery()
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

    """
    Release RealSense pipeline and background tag reporters on shutdown.
    """

    def kill(self):
        self._stop_pipeline_safely()
        if self.health_reporter is not None:
            self.health_reporter.close()
        if self.backup_reporter is not None:
            self.backup_reporter.close()

    """
    Format a timestamped media filename inside self.data_dir, e.g.
    ../data/colorImage_2026-04-16--19-00-12.jpg.
    """

    def _formatFileName(self, fileName: str, currentTime) -> str:
        stem, ext = os.path.splitext(fileName)
        timestamp = strftime("%Y-%m-%d--%H-%M-%S", gmtime(currentTime))
        return str(self.data_dir / f"{stem}_{timestamp}{ext}")
