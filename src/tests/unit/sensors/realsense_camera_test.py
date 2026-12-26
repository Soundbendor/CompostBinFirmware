"""Unit tests for RealsenseCamera D401 pipeline, disparity filtering, atomic export, and health telemetry."""

from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image
import pytest


def _load_realsense_module(fake_rs: ModuleType | None = None):
    rs_stub = fake_rs if fake_rs is not None else ModuleType("pyrealsense2")
    previous = sys.modules.get("pyrealsense2")
    sys.modules["pyrealsense2"] = rs_stub
    try:
        sys.modules.pop("drivers.sensors.RealsenseCamera", None)
        return importlib.import_module("drivers.sensors.RealsenseCamera")
    finally:
        if previous is None:
            sys.modules.pop("pyrealsense2", None)
        else:
            sys.modules["pyrealsense2"] = previous


def _make_synthetic_frameset(
    height: int = 16,
    width: int = 16,
    *,
    depth_raw_value: int = 3050,
    bgr_pixel: tuple[int, int, int] = (255, 0, 0),
):
    bgr_frame_data = np.zeros((height, width, 3), dtype=np.uint8)
    bgr_frame_data[:, :] = bgr_pixel
    depth_frame_data = np.full((height, width), depth_raw_value, dtype=np.uint16)

    depth_frame = Mock()
    depth_frame.get_data.return_value = depth_frame_data
    color_frame = Mock()
    color_frame.get_data.return_value = bgr_frame_data

    frameset = Mock()
    frameset.get_depth_frame.return_value = depth_frame
    frameset.get_color_frame.return_value = color_frame
    return frameset


def _make_structured_vertices(
    height: int = 16,
    width: int = 16,
    *,
    z_m: float = 0.305,
) -> np.ndarray:
    xs = np.linspace(-0.04, 0.04, width, dtype=np.float32)
    ys = np.linspace(-0.04, 0.04, height, dtype=np.float32)
    xg, yg = np.meshgrid(xs, ys)
    zg = np.full((height, width), z_m, dtype=np.float32)

    dtype = np.dtype([("f0", "<f4"), ("f1", "<f4"), ("f2", "<f4")])
    buf = np.empty(height * width, dtype=dtype)
    buf["f0"] = xg.reshape(-1)
    buf["f1"] = yg.reshape(-1)
    buf["f2"] = zg.reshape(-1)
    return buf


def _make_fake_rs(
    pipelines,
    devices_sequence,
    *,
    height: int = 16,
    width: int = 16,
    z_m: float = 0.305,
    order_log: list[str] | None = None,
):
    fake_rs = ModuleType("pyrealsense2")
    fake_rs.stream = SimpleNamespace(color="color", depth="depth")
    fake_rs.format = SimpleNamespace(bgr8="bgr8", z16="z16")
    fake_rs.option = SimpleNamespace(
        enable_auto_white_balance="enable_auto_white_balance",
        white_balance="white_balance",
        enable_auto_exposure="enable_auto_exposure",
        exposure="exposure",
        gain="gain",
        visual_preset="visual_preset",
        min_distance="min_distance",
        max_distance="max_distance",
        filter_magnitude="filter_magnitude",
        filter_smooth_alpha="filter_smooth_alpha",
        filter_smooth_delta="filter_smooth_delta",
        holes_fill="holes_fill",
    )

    class FakeROI:
        min_x = 0
        max_x = 0
        min_y = 0
        max_y = 0

    fake_rs.region_of_interest = FakeROI

    created_filters: list[tuple[str, object]] = []
    fake_rs._created_filters = created_filters

    def _make_filter(name: str):
        class FakeFilter:
            def __init__(self, *args):
                self.args = args
                self.options: dict[str, float] = {}
                self.process_calls = 0
                created_filters.append((name, self))

            def supports(self, _opt):
                return True

            def set_option(self, opt, val):
                self.options[opt] = val

            def process(self, frame):
                self.process_calls += 1
                if order_log is not None:
                    order_log.append(name)
                return frame

        return FakeFilter

    fake_rs.threshold_filter = _make_filter("threshold")
    fake_rs.disparity_transform = _make_filter("disparity")
    fake_rs.spatial_filter = _make_filter("spatial")
    fake_rs.temporal_filter = _make_filter("temporal")

    pipeline_iter = iter(pipelines)
    fake_rs.pipeline = Mock(side_effect=lambda: next(pipeline_iter))

    configs: list[Mock] = []
    fake_rs._configs = configs

    def _new_config():
        cfg = Mock()
        configs.append(cfg)
        return cfg

    fake_rs.config = Mock(side_effect=_new_config)

    def _align_process(frameset):
        if order_log is not None:
            order_log.append("align")
        return frameset

    align_mock = Mock()
    align_mock.process.side_effect = _align_process
    fake_rs.align = Mock(return_value=align_mock)

    vertices_buf = _make_structured_vertices(height, width, z_m=z_m)
    points = Mock()
    points.get_vertices.return_value = vertices_buf
    pc_mock = Mock()

    def _pc_calculate(_depth_frame):
        if order_log is not None:
            order_log.append("pointcloud")
        return points

    pc_mock.calculate.side_effect = _pc_calculate
    fake_rs.pointcloud = Mock(return_value=pc_mock)
    fake_rs._pointcloud_mock = pc_mock

    devices_iter = iter(devices_sequence)

    class FakeContext:
        def query_devices(self):
            return next(devices_iter, devices_sequence[-1] if devices_sequence else [])

    fake_rs.context = FakeContext
    return fake_rs


def _make_empty_profile() -> Mock:
    profile = Mock()
    profile.get_device.return_value.first_depth_sensor.return_value = None
    profile.get_device.return_value.query_sensors.return_value = []
    return profile


def test_default_stream_geometry_is_848x480_and_honors_env_overrides(monkeypatch):
    fake_rs = _make_fake_rs([Mock()], [])
    module = _load_realsense_module(fake_rs)

    cam_default = module.RealsenseCam(controllerPipe=Mock())
    assert (cam_default.config.width, cam_default.config.height, cam_default.config.fps) == (
        848,
        480,
        30,
    )
    assert cam_default.config.bin_radius_m is None
    assert cam_default.config.xy_bounds_m is None

    monkeypatch.setenv("REALSENSE_WIDTH", "1280")
    monkeypatch.setenv("REALSENSE_HEIGHT", "720")
    monkeypatch.setenv("REALSENSE_BIN_RADIUS_M", "0.14")
    monkeypatch.setenv("REALSENSE_XY_BOUNDS_M", "-0.12,0.12,-0.10,0.10")
    monkeypatch.setenv("REALSENSE_WHITE_BALANCE_KELVIN", "nan")
    cam_env = module.RealsenseCam(controllerPipe=Mock())
    assert (cam_env.config.width, cam_env.config.height) == (1280, 720)
    assert cam_env.config.bin_radius_m == pytest.approx(0.14)
    assert cam_env.config.xy_bounds_m == (-0.12, 0.12, -0.10, 0.10)
    # Non-finite float env values fall back cleanly to default.
    assert cam_env.config.white_balance_kelvin == pytest.approx(4600.0)


def test_initialize_sets_high_accuracy_preset_depth_scale_wb_and_central_ae_roi():
    roi_sensor = Mock()
    sensor = Mock()
    sensor.supports.return_value = True
    sensor.get_depth_scale.return_value = 0.0001
    sensor.as_roi_sensor.return_value = roi_sensor
    sensor.get_option_range.side_effect = lambda opt: (
        SimpleNamespace(min=2800.0, max=6500.0, step=10.0)
        if opt == "white_balance"
        else SimpleNamespace(min=0.0, max=5.0, step=1.0)
        if opt == "visual_preset"
        else SimpleNamespace(min=0.0, max=1.0, step=1.0)
    )
    sensor.get_option_value_description.side_effect = lambda _opt, val: (
        "High Accuracy" if int(val) == 3 else "Other"
    )

    device = Mock()
    device.first_depth_sensor.return_value = sensor
    device.query_sensors.return_value = [sensor]
    profile = Mock()
    profile.get_device.return_value = device

    pipeline = Mock()
    pipeline.start.return_value = profile
    pipeline.try_wait_for_frames.return_value = (True, Mock())
    fake_rs = _make_fake_rs([pipeline], [])
    module = _load_realsense_module(fake_rs)

    recorded: list[tuple[str, str]] = []
    cam = module.RealsenseCam(
        controllerPipe=Mock(),
        config=module.RealSenseConfig(white_balance_kelvin=7000.0),  # Clamped to 6500.0
    )
    cam.data = cam.createDataDict()
    with patch.object(module, "set_tag", side_effect=lambda k, v: recorded.append((k, v))):
        cam.initialize()

    assert cam.initialized is True
    assert cam.data["initialized"].value == 1
    assert cam.depth_scale == pytest.approx(0.0001)
    assert cam._pipeline_active is False
    assert [v for k, v in recorded if k == "REALSENSE_HEALTH"] == ["HEALTHY"]

    pipeline.start.assert_called_once()
    pipeline.stop.assert_called_once()
    sensor.set_option.assert_any_call("visual_preset", 3.0)
    sensor.set_option.assert_any_call("enable_auto_white_balance", 0.0)
    sensor.set_option.assert_any_call("white_balance", 6500.0)
    sensor.set_option.assert_any_call("enable_auto_exposure", 1.0)

    # Central 55% x 55% AE ROI on 848x480
    roi_sensor.set_region_of_interest.assert_called_once()
    roi = roi_sensor.set_region_of_interest.call_args[0][0]
    assert roi.min_x == round(848 * 0.225)
    assert roi.max_x == 848 - round(848 * 0.225) - 1
    assert roi.min_y == round(480 * 0.225)
    assert roi.max_y == 480 - round(480 * 0.225) - 1


def test_sensor_option_xu_errors_do_not_abort_sensor_configuration():
    sensor = Mock()
    sensor.supports.return_value = True
    sensor.get_depth_scale.return_value = 0.0001
    sensor.get_option.return_value = 0.0
    sensor.get_option_range.return_value = SimpleNamespace(min=0.0, max=6500.0, step=1.0)
    sensor.get_option_value_description.return_value = "Other"

    def _set_opt(opt, _val):
        if opt in ("visual_preset", "white_balance"):
            raise RuntimeError("get_xu(ctrl=1) failed! Last Error: Resource temporarily unavailable")

    sensor.set_option.side_effect = _set_opt

    device = Mock()
    device.first_depth_sensor.return_value = sensor
    device.query_sensors.return_value = [sensor]
    profile = Mock()
    profile.get_device.return_value = device

    pipeline = Mock()
    pipeline.start.return_value = profile
    pipeline.try_wait_for_frames.return_value = (True, Mock())
    fake_rs = _make_fake_rs([pipeline], [])
    module = _load_realsense_module(fake_rs)

    cam = module.RealsenseCam(controllerPipe=Mock(), config=module.RealSenseConfig())
    cam.data = cam.createDataDict()
    cam.initialize()

    assert cam.initialized is True
    sensor.set_option.assert_any_call("enable_auto_white_balance", 0.0)
    sensor.set_option.assert_any_call("white_balance", 4600.0)
    sensor.set_option.assert_any_call("enable_auto_exposure", 1.0)


def test_filter_returning_generic_rs_frame_wrapper_unwraps_via_as_frameset(tmp_path):
    frameset = _make_synthetic_frameset(16, 16, depth_raw_value=2600, bgr_pixel=(0, 255, 0))
    pipeline = Mock()
    pipeline.start.return_value = _make_empty_profile()
    pipeline.try_wait_for_frames.return_value = (True, frameset)

    fake_rs = _make_fake_rs([pipeline], [], height=16, width=16, z_m=0.26)

    # Emulate pyrealsense2.frame returned by filter.process(composite_frame):
    # has is_frameset()=True and as_frameset(), but NO get_depth_frame().
    class GenericFrameWrapper:
        def __init__(self, inner):
            self._inner = inner

        def is_frameset(self):
            return True

        def as_frameset(self):
            return self._inner

        def as_depth_frame(self):
            return None

    orig_threshold = fake_rs.threshold_filter

    class WrappingThreshold(orig_threshold):
        def process(self, frame):
            return GenericFrameWrapper(super().process(frame))

    fake_rs.threshold_filter = WrappingThreshold
    module = _load_realsense_module(fake_rs)

    pipe = Mock()
    cam = module.RealsenseCam(
        controllerPipe=pipe,
        config=module.RealSenseConfig(
            width=16,
            height=16,
            data_dir=tmp_path / "data",
            warmup_frames=0,
            capture_frames=2,
            max_capture_attempts=1,
        ),
    )
    cam.testing = True
    cam.data = cam.createDataDict()
    cam.getEvent("CAPTURE").set()
    cam.measure()

    sent = pipe.send.call_args[0][0]
    assert set(sent) == {"topologyMap", "depthImage", "colorImage"}


def test_measure_runs_6frame_disparity_chain_stops_stream_before_export_and_writes_atomically(
    tmp_path, monkeypatch
):
    order_log: list[str] = []
    frameset = _make_synthetic_frameset(16, 16, depth_raw_value=2300, bgr_pixel=(255, 0, 0))
    # Inject an 8x8 z=0 invalid block (aligned to JPEG MCU) to verify black mapping in depthImage.jpg.
    frameset.get_depth_frame().get_data()[:8, :8] = 0

    pipeline = Mock()
    pipeline.start.return_value = _make_empty_profile()
    pipeline.try_wait_for_frames.return_value = (True, frameset)
    pipeline.stop.side_effect = lambda: order_log.append("pipeline_stop")

    fake_rs = _make_fake_rs([pipeline], [], height=16, width=16, z_m=0.23, order_log=order_log)
    module = _load_realsense_module(fake_rs)

    orig_build_ply = module.build_and_write_binary_ply

    def _recording_build_ply(*args, **kwargs):
        order_log.append("export_ply")
        return orig_build_ply(*args, **kwargs)

    monkeypatch.setattr(module, "build_and_write_binary_ply", _recording_build_ply)

    data_dir = tmp_path / "data"
    pipe = Mock()
    cam = module.RealsenseCam(
        controllerPipe=pipe,
        config=module.RealSenseConfig(
            width=16,
            height=16,
            fps=30,
            data_dir=data_dir,
            warmup_frames=4,
            capture_frames=6,
        ),
    )
    cam.testing = True
    cam.data = cam.createDataDict()
    cam.getEvent("CAPTURE").set()

    cam.measure()

    assert not cam.getEvent("CAPTURE").is_set()
    assert pipeline.try_wait_for_frames.call_count == 10  # 4 warmup + 6 capture
    pipeline.start.assert_called_once()
    pipeline.stop.assert_called_once()
    fake_rs._pointcloud_mock.map_to.assert_not_called()

    # Every 6-frame filter step runs BEFORE pointcloud, BEFORE 2D align,
    # and the USB stream stops BEFORE CPU/disk PLY export begins.
    assert order_log.index("pointcloud") < order_log.index("align")
    assert order_log.index("align") < order_log.index("pipeline_stop")
    assert order_log.index("pipeline_stop") < order_log.index("export_ply")
    assert order_log[:5] == ["threshold", "disparity", "spatial", "temporal", "disparity"]
    assert len([x for x in order_log if x == "temporal"]) == 6

    # Verify filter tuning options were configured.
    filter_map = {name: obj for name, obj in fake_rs._created_filters}
    assert filter_map["spatial"].options["filter_magnitude"] == 2.0
    assert filter_map["spatial"].options["filter_smooth_alpha"] == 0.5
    assert filter_map["spatial"].options["filter_smooth_delta"] == 20.0
    assert filter_map["spatial"].options["holes_fill"] == 1.0
    assert filter_map["temporal"].options["filter_smooth_alpha"] == 0.4
    assert filter_map["temporal"].options["filter_smooth_delta"] == 20.0
    assert filter_map["temporal"].options["holes_fill"] == 3.0

    # Verify all 3 outputs exist, no .tmp_* staging files remain, and binary PLY is valid.
    sent = pipe.send.call_args[0][0]
    assert set(sent) == {"topologyMap", "depthImage", "colorImage"}
    assert list(data_dir.glob(".tmp_*")) == []

    color_path = Path(sent["colorImage"])
    depth_path = Path(sent["depthImage"])
    ply_path = Path(sent["topologyMap"])
    assert color_path.is_file() and depth_path.is_file() and ply_path.is_file()
    ply_bytes = ply_path.read_bytes()
    assert ply_bytes.startswith(b"ply\nformat binary_little_endian 1.0\n")
    assert b"element face" not in ply_bytes[: ply_bytes.index(b"end_header\n")]

    with Image.open(color_path) as color_img:
        assert color_img.mode == "RGB"
        assert color_img.size == (16, 16)
        r, g, b = color_img.getpixel((8, 8))
        assert b > 240 and r < 15 and g < 15

    with Image.open(depth_path) as depth_img:
        assert depth_img.mode == "RGB"
        assert depth_img.size == (16, 16)
        # Invalid pixel (0, 0) maps to pure black (JPEG near-0).
        r0, g0, b0 = depth_img.getpixel((0, 0))
        assert r0 < 20 and g0 < 20 and b0 < 20
        # Valid 0.23m midpoint pixel maps to Jet green/yellow (not black).
        rm, gm, bm = depth_img.getpixel((8, 8))
        assert gm > 180


def test_export_failure_cleans_temp_files_without_triggering_usb_reset(tmp_path, monkeypatch):
    frameset = _make_synthetic_frameset(16, 16, depth_raw_value=2500)
    pipeline = Mock()
    pipeline.start.return_value = _make_empty_profile()
    pipeline.try_wait_for_frames.return_value = (True, frameset)

    dev = Mock()
    fake_rs = _make_fake_rs([pipeline], [[dev]])
    module = _load_realsense_module(fake_rs)

    data_dir = tmp_path / "data"
    pipe = Mock()
    cam = module.RealsenseCam(
        controllerPipe=pipe,
        config=module.RealSenseConfig(
            width=16,
            height=16,
            data_dir=data_dir,
            warmup_frames=0,
            capture_frames=1,
            max_capture_attempts=3,
        ),
    )
    cam.testing = True
    cam.data = cam.createDataDict()

    # Fail after PLY has already been staged; disk error must NOT reset the USB camera.
    monkeypatch.setattr(module, "_save_rgb_jpeg", Mock(side_effect=OSError("disk full")))
    recorded: list[tuple[str, str]] = []
    cam.getEvent("CAPTURE").set()
    with patch.object(module, "set_tag", side_effect=lambda k, v: recorded.append((k, v))):
        cam.measure()

    sent = pipe.send.call_args[0][0]
    assert "error" in sent
    assert list(data_dir.iterdir()) == []
    pipeline.start.assert_called_once()
    dev.hardware_reset.assert_not_called()
    assert recorded == []


def test_atomic_commit_rolls_back_already_replaced_files_on_partial_replace_failure(
    tmp_path, monkeypatch
):
    frameset = _make_synthetic_frameset(16, 16, depth_raw_value=2500)
    pipeline = Mock()
    pipeline.start.return_value = _make_empty_profile()
    pipeline.try_wait_for_frames.return_value = (True, frameset)

    fake_rs = _make_fake_rs([pipeline], [])
    module = _load_realsense_module(fake_rs)

    data_dir = tmp_path / "data"
    pipe = Mock()
    cam = module.RealsenseCam(
        controllerPipe=pipe,
        config=module.RealSenseConfig(
            width=16,
            height=16,
            data_dir=data_dir,
            warmup_frames=0,
            capture_frames=1,
            max_capture_attempts=1,
        ),
    )
    cam.testing = True
    cam.data = cam.createDataDict()

    real_replace = os.replace
    calls = 0

    def _flaky_replace(src, dst):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("rename failed on second artifact")
        return real_replace(src, dst)

    monkeypatch.setattr(module.os, "replace", _flaky_replace)
    cam.getEvent("CAPTURE").set()
    cam.measure()

    sent = pipe.send.call_args[0][0]
    assert "error" in sent
    # Both the first committed artifact and all remaining .tmp_* files must be gone.
    assert list(data_dir.iterdir()) == []


def test_measure_recovers_via_hardware_reset_with_uvc_sensor_settle(tmp_path):
    frameset = _make_synthetic_frameset(16, 16, depth_raw_value=2500)
    profile = _make_empty_profile()

    p1 = Mock()
    p1.start.return_value = profile
    p1.try_wait_for_frames.return_value = (False, None)

    p2 = Mock()
    p2.start.return_value = profile
    p2.try_wait_for_frames.return_value = (True, frameset)

    dev = Mock()
    # First re-enumeration attempt sees uvcvideo not yet ready; second succeeds.
    dev.query_sensors.side_effect = [RuntimeError("uvc not bound"), [Mock()]]
    fake_rs = _make_fake_rs([p1, p2], [[dev], [], [dev], [dev]])
    module = _load_realsense_module(fake_rs)

    pipe = Mock()
    cam = module.RealsenseCam(
        controllerPipe=pipe,
        config=module.RealSenseConfig(
            width=16,
            height=16,
            data_dir=tmp_path / "data",
            warmup_frames=1,
            capture_frames=2,
            max_capture_attempts=2,
            reset_disconnect_delay_s=0.0,
            reset_timeout_s=1.0,
            reset_poll_interval_s=0.01,
            reset_uvc_settle_delay_s=0.0,
            retry_backoff_s=0.0,
        ),
    )
    cam.testing = True
    cam.data = cam.createDataDict()
    cam.getEvent("CAPTURE").set()
    cam.measure()

    dev.hardware_reset.assert_called_once()
    assert dev.query_sensors.call_count == 2
    p1.stop.assert_called_once()
    p2.stop.assert_called_once()
    sent = pipe.send.call_args[0][0]
    assert set(sent) == {"topologyMap", "depthImage", "colorImage"}


def test_chronic_low_fill_rate_reports_degraded_health_tag_and_recovers(tmp_path):
    # Mostly zero depth -> valid_roi_ratio = 0.0 (< 0.50)
    bad_frameset = _make_synthetic_frameset(16, 16, depth_raw_value=0)
    good_frameset = _make_synthetic_frameset(16, 16, depth_raw_value=2800)

    pipeline = Mock()
    pipeline.start.return_value = _make_empty_profile()
    pipeline.try_wait_for_frames.side_effect = [
        (True, bad_frameset),
        (True, bad_frameset),
        (True, bad_frameset),
        (True, good_frameset),
    ]

    fake_rs = _make_fake_rs([pipeline], [], height=16, width=16, z_m=0.28)
    module = _load_realsense_module(fake_rs)

    recorded: list[tuple[str, str]] = []
    pipe = Mock()
    cam = module.RealsenseCam(
        controllerPipe=pipe,
        config=module.RealSenseConfig(
            width=16,
            height=16,
            data_dir=tmp_path / "data",
            warmup_frames=0,
            capture_frames=1,
            chronic_low_fill_threshold=3,
        ),
    )
    cam.testing = True
    cam.data = cam.createDataDict()

    with patch.object(module, "set_tag", side_effect=lambda k, v: recorded.append((k, v))):
        for _ in range(3):
            cam.getEvent("CAPTURE").set()
            cam.measure()
        assert [v for k, v in recorded if k == "REALSENSE_HEALTH"] == ["DEGRADED"]

        # 4th capture recovers fill rate -> HEALTHY.
        cam.getEvent("CAPTURE").set()
        cam.measure()
        assert [v for k, v in recorded if k == "REALSENSE_HEALTH"] == ["DEGRADED", "HEALTHY"]


def test_measure_sends_error_dict_and_reports_unhealthy_when_retries_exhausted():
    p1 = Mock()
    p1.start.side_effect = RuntimeError("No device connected")
    p2 = Mock()
    p2.start.side_effect = RuntimeError("No device connected")

    dev = Mock()
    fake_rs = _make_fake_rs([p1, p2], [[dev], []])
    module = _load_realsense_module(fake_rs)

    recorded: list[tuple[str, str]] = []
    pipe = Mock()
    cam = module.RealsenseCam(
        controllerPipe=pipe,
        config=module.RealSenseConfig(
            width=16,
            height=16,
            fps=30,
            warmup_frames=0,
            capture_frames=1,
            max_capture_attempts=2,
            reset_disconnect_delay_s=0.0,
            reset_timeout_s=0.01,
            reset_poll_interval_s=0.01,
            reset_uvc_settle_delay_s=0.0,
            retry_backoff_s=0.0,
        ),
    )
    cam.testing = True
    cam.data = cam.createDataDict()
    cam.getEvent("CAPTURE").set()

    with patch.object(module, "set_tag", side_effect=lambda k, v: recorded.append((k, v))):
        cam.measure()

    assert cam.initialized is False
    assert cam.data["initialized"].value == 0
    assert not cam.getEvent("CAPTURE").is_set()
    assert [v for k, v in recorded if k == "REALSENSE_HEALTH"] == ["UNHEALTHY"]
    pipe.send.assert_called_once()
    sent = pipe.send.call_args[0][0]
    assert "error" in sent
    assert "No device connected" in sent["error"]


def test_realsense_diag_runs_3d_scan_healthcheck_and_outputs_json(capsys, monkeypatch):
    frameset = _make_synthetic_frameset(16, 16, depth_raw_value=2400, bgr_pixel=(10, 20, 30))
    pipeline = Mock()
    pipeline.start.return_value = _make_empty_profile()
    pipeline.try_wait_for_frames.return_value = (True, frameset)

    fake_rs = _make_fake_rs([pipeline], [], height=16, width=16, z_m=0.24)
    module = _load_realsense_module(fake_rs)
    monkeypatch.setattr(
        module.RealSenseConfig,
        "from_env",
        classmethod(
            lambda cls, **kw: cls(width=16, height=16, warmup_frames=0, capture_frames=1, **kw)
        ),
    )

    from tools.realsense_diag import parse_args, run_healthcheck

    rc = run_healthcheck(parse_args(["--no-led", "--json"]))
    assert rc == 0
    pipeline.stop.assert_called_once()

    report = json.loads(capsys.readouterr().out)
    assert report["passed"] is True
    assert report["valid_roi_ratio"] == pytest.approx(1.0)
    assert report["median_depth_m"] == pytest.approx(0.24)
    assert report["point_count"] > 0
    assert report["cloud_extents_m"] is not None
