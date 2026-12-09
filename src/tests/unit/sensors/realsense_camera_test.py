"""Unit tests for RealsenseCamera image encoding, on-demand streaming, and USB reset recovery."""

import importlib
import os
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import numpy as np
from PIL import Image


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


def _make_aligned_frames_mock():
    bgr_frame_data = np.zeros((16, 16, 3), dtype=np.uint8)
    bgr_frame_data[:, :, 0] = 255
    depth_frame_data = np.full((16, 16), 20000, dtype=np.uint16)

    depth_frame = Mock()
    depth_frame.get_data.return_value = depth_frame_data
    color_frame = Mock()
    color_frame.get_data.return_value = bgr_frame_data

    aligned_frames = Mock()
    aligned_frames.get_depth_frame.return_value = depth_frame
    aligned_frames.get_color_frame.return_value = color_frame
    return aligned_frames


def _make_fake_rs(pipelines, devices_sequence):
    fake_rs = ModuleType("pyrealsense2")
    fake_rs.stream = SimpleNamespace(color="color", depth="depth")
    fake_rs.format = SimpleNamespace(bgr8="bgr8", z16="z16")
    fake_rs.option = SimpleNamespace(
        enable_auto_white_balance="enable_auto_white_balance",
        white_balance="white_balance",
        enable_auto_exposure="enable_auto_exposure",
        exposure="exposure",
        gain="gain",
    )

    pipeline_iter = iter(pipelines)
    fake_rs.pipeline = Mock(side_effect=lambda: next(pipeline_iter))
    fake_rs.config = Mock(side_effect=lambda: Mock())

    aligned_frames = _make_aligned_frames_mock()
    align_mock = Mock()
    align_mock.process.return_value = aligned_frames
    fake_rs.align = Mock(return_value=align_mock)

    points = Mock()
    points.export_to_ply.side_effect = lambda path, _cf: Path(path).write_text("ply\n")
    pc_mock = Mock()
    pc_mock.calculate.return_value = points
    fake_rs.pointcloud = Mock(return_value=pc_mock)

    devices_iter = iter(devices_sequence)

    class FakeContext:
        def query_devices(self):
            return next(devices_iter, devices_sequence[-1] if devices_sequence else [])

    fake_rs.context = FakeContext
    return fake_rs


def test_scale_depth_to_uint8_rounds_and_saturates():
    module = _load_realsense_module()
    depth = np.array([[0, 1000, 8500, 20000]], dtype=np.uint16)

    scaled = module._scale_depth_to_uint8(depth, alpha=0.03)

    assert scaled.dtype == np.uint8
    assert scaled.tolist() == [[0, 30, 255, 255]]


def test_colorize_depth_rgb_matches_jet_anchors():
    module = _load_realsense_module()
    # 0 -> 0, 1067 * 0.03 = 32.01 -> 32, 20000 * 0.03 -> 255
    depth = np.array([[0, 1067, 20000]], dtype=np.uint16)

    rgb = module._colorize_depth_rgb(depth, alpha=0.03)

    assert rgb.shape == (1, 3, 3)
    assert rgb.dtype == np.uint8
    assert tuple(int(c) for c in rgb[0, 0]) == (0, 0, 128)
    assert tuple(int(c) for c in rgb[0, 1]) == (0, 0, 255)
    assert tuple(int(c) for c in rgb[0, 2]) == (128, 0, 0)


def test_measure_saves_rgb_jpegs_ply_and_sends_filenames(tmp_path):
    module = _load_realsense_module()

    src_dir = tmp_path / "src"
    data_dir = tmp_path / "data"
    src_dir.mkdir()
    data_dir.mkdir()

    aligned_frames = _make_aligned_frames_mock()

    points = Mock()
    points.export_to_ply.side_effect = lambda path, _cf: Path(path).write_text("ply\n")

    pipe = Mock()
    cam = module.RealsenseCam(
        controllerPipe=pipe,
        width=16,
        height=16,
        fps=30,
        warmup_frames=0,
    )
    cam.testing = True
    cam.initialized = True
    cam.realsense_pipeline = Mock()
    cam.realsense_pipeline.try_wait_for_frames.return_value = (True, Mock())
    cam.realsense_align = Mock()
    cam.realsense_align.process.return_value = aligned_frames
    cam.realsense_colorizer = Mock()
    cam.realsense_pointcloud = Mock()
    cam.realsense_pointcloud.calculate.return_value = points
    cam.getEvent("CAPTURE").set()

    previous_cwd = Path.cwd()
    os.chdir(src_dir)
    try:
        cam.measure()
    finally:
        os.chdir(previous_cwd)

    assert not cam.getEvent("CAPTURE").is_set()
    cam.realsense_pipeline.start.assert_called_once()
    cam.realsense_pipeline.stop.assert_called_once()
    pipe.send.assert_called_once()
    sent = pipe.send.call_args[0][0]
    assert set(sent) == {"topologyMap", "depthImage", "colorImage"}

    color_path = (src_dir / sent["colorImage"]).resolve()
    depth_path = (src_dir / sent["depthImage"]).resolve()
    ply_path = (src_dir / sent["topologyMap"]).resolve()
    assert color_path.is_file()
    assert depth_path.is_file()
    assert ply_path.is_file()

    with Image.open(color_path) as color_img:
        assert color_img.mode == "RGB"
        assert color_img.size == (16, 16)
        r, g, b = color_img.getpixel((8, 8))
        assert b > 240 and r < 15 and g < 15

    with Image.open(depth_path) as depth_img:
        assert depth_img.mode == "RGB"
        assert depth_img.size == (16, 16)
        r, g, b = depth_img.getpixel((8, 8))
        assert r > 110 and g < 15 and b < 15


def test_initialize_probes_configures_manual_wb_and_stops_pipeline():
    sensor = Mock()
    sensor.supports.return_value = True
    sensor.get_option_range.side_effect = lambda opt: (
        SimpleNamespace(min=2800.0, max=6500.0)
        if opt == "white_balance"
        else SimpleNamespace(min=0.0, max=1.0)
    )
    profile = Mock()
    profile.get_device.return_value.query_sensors.return_value = [sensor]

    pipeline = Mock()
    pipeline.start.return_value = profile
    fake_rs = _make_fake_rs([pipeline], [])
    module = _load_realsense_module(fake_rs)

    cam = module.RealsenseCam(
        controllerPipe=Mock(),
        width=16,
        height=16,
        fps=30,
        white_balance_kelvin=7000.0,  # Clamped to 6500.0
    )
    cam.data = cam.createDataDict()
    cam.initialize()

    assert cam.initialized is True
    assert cam.data["initialized"].value == 1
    assert cam._pipeline_active is False
    pipeline.start.assert_called_once()
    pipeline.stop.assert_called_once()
    sensor.set_option.assert_any_call("enable_auto_white_balance", 0.0)
    sensor.set_option.assert_any_call("white_balance", 6500.0)
    sensor.set_option.assert_any_call("enable_auto_exposure", 1.0)


def test_measure_flushes_warmup_frames_and_stops_pipeline_after_capture(tmp_path):
    src_dir = tmp_path / "src"
    data_dir = tmp_path / "data"
    src_dir.mkdir()
    data_dir.mkdir()

    profile = Mock()
    profile.get_device.return_value.query_sensors.return_value = []
    pipeline = Mock()
    pipeline.start.return_value = profile
    pipeline.try_wait_for_frames.return_value = (True, Mock())

    fake_rs = _make_fake_rs([pipeline], [])
    module = _load_realsense_module(fake_rs)

    pipe = Mock()
    cam = module.RealsenseCam(
        controllerPipe=pipe,
        width=16,
        height=16,
        fps=30,
        warmup_frames=4,
    )
    cam.testing = True
    cam.data = cam.createDataDict()
    cam.getEvent("CAPTURE").set()

    previous_cwd = Path.cwd()
    os.chdir(src_dir)
    try:
        cam.measure()
    finally:
        os.chdir(previous_cwd)

    assert pipeline.try_wait_for_frames.call_count == 5  # 4 warmup + 1 capture
    pipeline.start.assert_called_once()
    pipeline.stop.assert_called_once()
    assert not cam.getEvent("CAPTURE").is_set()
    sent = pipe.send.call_args[0][0]
    assert set(sent) == {"topologyMap", "depthImage", "colorImage"}


def test_measure_recovers_via_hardware_reset_after_frame_timeout(tmp_path):
    src_dir = tmp_path / "src"
    data_dir = tmp_path / "data"
    src_dir.mkdir()
    data_dir.mkdir()

    profile = Mock()
    profile.get_device.return_value.query_sensors.return_value = []

    p1 = Mock()
    p1.start.return_value = profile
    p1.try_wait_for_frames.return_value = (False, None)

    p2 = Mock()
    p2.start.return_value = profile
    p2.try_wait_for_frames.return_value = (True, Mock())

    dev = Mock()
    fake_rs = _make_fake_rs([p1, p2], [[dev], [], [dev]])
    module = _load_realsense_module(fake_rs)

    pipe = Mock()
    cam = module.RealsenseCam(
        controllerPipe=pipe,
        width=16,
        height=16,
        fps=30,
        warmup_frames=1,
        max_capture_attempts=2,
        reset_disconnect_delay_s=0.0,
        reset_timeout_s=1.0,
        reset_poll_interval_s=0.01,
        retry_backoff_s=0.0,
    )
    cam.testing = True
    cam.data = cam.createDataDict()
    cam.getEvent("CAPTURE").set()

    previous_cwd = Path.cwd()
    os.chdir(src_dir)
    try:
        cam.measure()
    finally:
        os.chdir(previous_cwd)

    dev.hardware_reset.assert_called_once()
    p1.stop.assert_called_once()
    p2.stop.assert_called_once()
    assert not cam.getEvent("CAPTURE").is_set()
    sent = pipe.send.call_args[0][0]
    assert set(sent) == {"topologyMap", "depthImage", "colorImage"}


def test_measure_recovers_via_hardware_reset_after_runtime_error(tmp_path):
    src_dir = tmp_path / "src"
    data_dir = tmp_path / "data"
    src_dir.mkdir()
    data_dir.mkdir()

    profile = Mock()
    profile.get_device.return_value.query_sensors.return_value = []

    p1 = Mock()
    p1.start.side_effect = RuntimeError("USB stall")

    p2 = Mock()
    p2.start.return_value = profile
    p2.try_wait_for_frames.return_value = (True, Mock())

    dev = Mock()
    fake_rs = _make_fake_rs([p1, p2], [[dev], [dev]])
    module = _load_realsense_module(fake_rs)

    pipe = Mock()
    cam = module.RealsenseCam(
        controllerPipe=pipe,
        width=16,
        height=16,
        fps=30,
        warmup_frames=0,
        max_capture_attempts=2,
        reset_disconnect_delay_s=0.0,
        reset_timeout_s=1.0,
        reset_poll_interval_s=0.01,
        retry_backoff_s=0.0,
    )
    cam.testing = True
    cam.data = cam.createDataDict()
    cam.getEvent("CAPTURE").set()

    previous_cwd = Path.cwd()
    os.chdir(src_dir)
    try:
        cam.measure()
    finally:
        os.chdir(previous_cwd)

    dev.hardware_reset.assert_called_once()
    assert fake_rs.pipeline.call_count == 2
    p2.stop.assert_called_once()
    assert not cam.getEvent("CAPTURE").is_set()
    sent = pipe.send.call_args[0][0]
    assert set(sent) == {"topologyMap", "depthImage", "colorImage"}


def test_measure_sends_error_dict_and_clears_capture_when_retries_exhausted():
    p1 = Mock()
    p1.start.side_effect = RuntimeError("No device connected")
    p2 = Mock()
    p2.start.side_effect = RuntimeError("No device connected")

    dev = Mock()
    fake_rs = _make_fake_rs([p1, p2], [[dev], []])
    module = _load_realsense_module(fake_rs)

    pipe = Mock()
    cam = module.RealsenseCam(
        controllerPipe=pipe,
        width=16,
        height=16,
        fps=30,
        warmup_frames=0,
        max_capture_attempts=2,
        reset_disconnect_delay_s=0.0,
        reset_timeout_s=0.01,
        reset_poll_interval_s=0.01,
        retry_backoff_s=0.0,
    )
    cam.testing = True
    cam.data = cam.createDataDict()
    cam.getEvent("CAPTURE").set()

    cam.measure()

    assert cam.initialized is False
    assert cam.data["initialized"].value == 0
    assert not cam.getEvent("CAPTURE").is_set()
    pipe.send.assert_called_once()
    sent = pipe.send.call_args[0][0]
    assert "error" in sent
    assert "No device connected" in sent["error"]
