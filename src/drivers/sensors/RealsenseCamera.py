"""
Will Richards, Oregon State University, 2024

Abstraction layer for the D405/D401 Intel Realsense depth camera
"""

import logging
from multiprocessing import Event
import os
from time import gmtime, monotonic, sleep, strftime, time

import numpy as np
from PIL import Image
import pyrealsense2 as rs

from drivers.DriverBase import DriverBase

DEFAULT_WHITE_BALANCE_KELVIN = 4600.0
DEFAULT_WARMUP_FRAMES = 15
DEFAULT_FRAME_TIMEOUT_MS = 5000
DEFAULT_MAX_CAPTURE_ATTEMPTS = 3
DEFAULT_RESET_DISCONNECT_DELAY_S = 1.0
DEFAULT_RESET_TIMEOUT_S = 5.0
DEFAULT_RESET_POLL_INTERVAL_S = 0.25
DEFAULT_RETRY_BACKOFF_S = 0.5


def _parse_optional_float_env(name: str, default: float | None = None) -> float | None:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError:
        logging.warning("Invalid float for %s=%r; using default %r", name, raw, default)
        return default


def _build_jet_lut_rgb() -> np.ndarray:
    xp = (0.0, 0.125, 0.375, 0.625, 0.875, 1.0)
    v = np.linspace(0.0, 1.0, 256)
    r = np.rint(np.interp(v, xp, (0.0, 0.0, 0.0, 1.0, 1.0, 0.5)) * 255.0).astype(
        np.uint8
    )
    g = np.rint(np.interp(v, xp, (0.0, 0.0, 1.0, 1.0, 0.0, 0.0)) * 255.0).astype(
        np.uint8
    )
    b = np.rint(np.interp(v, xp, (0.5, 1.0, 1.0, 0.0, 0.0, 0.0)) * 255.0).astype(
        np.uint8
    )
    return np.stack((r, g, b), axis=1)


_JET_LUT_RGB = _build_jet_lut_rgb()


def _scale_depth_to_uint8(depth_image: np.ndarray, alpha: float = 0.03) -> np.ndarray:
    return np.clip(np.rint(np.abs(depth_image) * alpha), 0, 255).astype(np.uint8)


def _colorize_depth_rgb(depth_image: np.ndarray, alpha: float = 0.03) -> np.ndarray:
    return _JET_LUT_RGB[_scale_depth_to_uint8(depth_image, alpha=alpha)]


def _save_rgb_jpeg(rgb_image: np.ndarray, output_path: str) -> None:
    Image.fromarray(np.ascontiguousarray(rgb_image), mode="RGB").save(
        output_path, format="JPEG", quality=95
    )


class RealsenseCam(DriverBase):
    """
    Construct a new instance of the camera
    """

    def __init__(
        self,
        controllerPipe,
        width=640,
        height=480,
        fps=30,
        *,
        warmup_frames: int = DEFAULT_WARMUP_FRAMES,
        frame_timeout_ms: int = DEFAULT_FRAME_TIMEOUT_MS,
        max_capture_attempts: int = DEFAULT_MAX_CAPTURE_ATTEMPTS,
        white_balance_kelvin: float | None = None,
        manual_exposure_us: float | None = None,
        manual_gain: float | None = None,
        reset_disconnect_delay_s: float = DEFAULT_RESET_DISCONNECT_DELAY_S,
        reset_timeout_s: float = DEFAULT_RESET_TIMEOUT_S,
        reset_poll_interval_s: float = DEFAULT_RESET_POLL_INTERVAL_S,
        retry_backoff_s: float = DEFAULT_RETRY_BACKOFF_S,
    ):
        super().__init__("Realsense")

        self.loopTime = 0.15
        self.framerate = fps
        self.camera_width = width
        self.camera_height = height

        self.warmup_frames = max(0, int(warmup_frames))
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
        self.reset_disconnect_delay_s = max(0.0, float(reset_disconnect_delay_s))
        self.reset_timeout_s = max(0.0, float(reset_timeout_s))
        self.reset_poll_interval_s = max(0.01, float(reset_poll_interval_s))
        self.retry_backoff_s = max(0.0, float(retry_backoff_s))

        # Realsense parameters
        self.realsense_pipeline = None
        self.realsense_config = None
        self.realsense_colorizer = None
        self.realsense_pointcloud = None
        self.realsense_align = None
        self.realsense_profile = None
        self._pipeline_active = False
        self.controllerConnection = controllerPipe

        # List of events to hold
        self.events = {"CAPTURE": Event()}

    def _set_initialized(self, flag: bool) -> None:
        self.initialized = bool(flag)
        if getattr(self, "data", None) and "initialized" in self.data:
            self.data["initialized"].value = 1 if flag else 0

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
        if self.realsense_pointcloud is None:
            self.realsense_pointcloud = rs.pointcloud()
        if self.realsense_align is None:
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

    def _configure_sensor_options(self, profile) -> None:
        options = getattr(rs, "option", None)
        if options is None or profile is None:
            return

        try:
            device = profile.get_device()
            sensors = device.query_sensors()
        except Exception as exc:
            logging.warning("Unable to query RealSense sensors for option setup: %s", exc)
            return

        if not hasattr(sensors, "__iter__"):
            return

        awb_opt = getattr(options, "enable_auto_white_balance", None)
        wb_opt = getattr(options, "white_balance", None)
        ae_opt = getattr(options, "enable_auto_exposure", None)
        exposure_opt = getattr(options, "exposure", None)
        gain_opt = getattr(options, "gain", None)

        for sensor in sensors:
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
                if len(list(context_cls().query_devices())) > 0:
                    logging.info("RealSense device re-enumerated after hardware_reset()")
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

    def _export_capture_files(self, depth_frame, color_frame) -> dict[str, str]:
        current_time = time()
        file_names = {
            "topologyMap": self._formatFileName("depth.ply", current_time),
            "depthImage": self._formatFileName("depthImage.jpg", current_time),
            "colorImage": self._formatFileName("colorImage.jpg", current_time),
        }

        depth_image = np.asanyarray(depth_frame.get_data())
        color_image = np.asanyarray(color_frame.get_data())
        depth_rgb = _colorize_depth_rgb(depth_image, alpha=0.03)

        self.realsense_pointcloud.map_to(color_frame)
        points = self.realsense_pointcloud.calculate(depth_frame)
        points.export_to_ply(file_names["topologyMap"], color_frame)

        _save_rgb_jpeg(depth_rgb, file_names["depthImage"])
        # color_frame uses rs.format.bgr8; convert BGR -> RGB before saving JPEG.
        _save_rgb_jpeg(color_image[..., ::-1], file_names["colorImage"])
        return file_names

    """
    Probe the RealSense camera at boot, verify options, and immediately stop
    the pipeline so the D401 stays idle between scans instead of streaming 24/7.
    """

    def initialize(self):
        for attempt in range(1, 3):
            try:
                self._ensure_pipeline_objects()
                profile = self._start_pipeline()
                self._configure_sensor_options(profile)
                self._stop_pipeline_safely()
                logging.info("Successfully initialized realsense camera!")
                self._set_initialized(True)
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

    def _capture_with_recovery(self) -> dict[str, str]:
        last_error: Exception | None = None

        for attempt in range(1, self.max_capture_attempts + 1):
            try:
                self._ensure_pipeline_objects()
                profile = self._start_pipeline()
                self._configure_sensor_options(profile)

                for _ in range(self.warmup_frames):
                    ok, _ = self._wait_for_frames()
                    if not ok:
                        raise RuntimeError("Timed out waiting for RealSense warmup frame")

                ok, frames = self._wait_for_frames()
                if not ok or frames is None:
                    raise RuntimeError("Timed out waiting for RealSense capture frame")

                aligned_frames = self.realsense_align.process(frames)
                depth_frame = aligned_frames.get_depth_frame()
                color_frame = aligned_frames.get_color_frame()
                if not depth_frame or not color_frame:
                    raise RuntimeError("RealSense returned incomplete aligned frames")

                file_names = self._export_capture_files(depth_frame, color_frame)
                self._set_initialized(True)
                logging.info("Captured frames successfully!")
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
        logging.error(
            "RealSense capture failed after %d attempts: %s",
            self.max_capture_attempts,
            last_error,
        )
        return {"error": str(last_error) if last_error is not None else "capture failed"}

    """
    Check if the CAPTURE event was triggered this cycle and if so capture
    depthImage, colorImage and .ply depth file on-demand.
    """

    def measure(self) -> None:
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
    Release RealSense pipeline on shutdown
    """

    def kill(self):
        self._stop_pipeline_safely()

    """
    Given a generic file name like colorImage.jpg format it to be saved in ../data/colorImage_2024-04-16--19--00-12.jpg
    """

    def _formatFileName(self, fileName: str, currentTime):
        fileNameSplit = fileName.split(".")
        outputFile = strftime(
            f"../data/{fileNameSplit[0]}_%Y-%m-%d--%H-%M-%S.{fileNameSplit[1]}",
            gmtime(currentTime),
        )
        return outputFile

    def _exportRGBD(self, points, color_image, fileNames):
        vtx = np.asanyarray(points.get_vertices())
        rgbd_tensor = np.zeros((self.camera_height, self.camera_width, 4), np.int32)

        r, g, b = color_image[:, :, 0], color_image[:, :, 1], color_image[:, :, 2]
        # For each line in the
        totalIndex = 0
        for vertical in range(self.camera_height):
            for horizontal in range(self.camera_width):
                rgbd_tensor[vertical][horizontal][0] = int(r[vertical][horizontal])
                rgbd_tensor[vertical][horizontal][1] = int(g[vertical][horizontal])
                rgbd_tensor[vertical][horizontal][2] = int(b[vertical][horizontal])
                rgbd_tensor[vertical][horizontal][3] = int((vtx[totalIndex][2] * 1000))
                totalIndex += 1
        with open(fileNames["RGBDTensor"], "wb") as f:
            np.save(f, rgbd_tensor)
