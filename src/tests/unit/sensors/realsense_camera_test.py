"""Unit tests for RealsenseCamera NumPy/Pillow image encoding without hardware."""

import importlib
import os
from pathlib import Path
import sys
from types import ModuleType
from unittest.mock import Mock

import numpy as np
from PIL import Image


def _load_realsense_module():
    fake_rs = ModuleType("pyrealsense2")
    previous = sys.modules.get("pyrealsense2")
    sys.modules["pyrealsense2"] = fake_rs
    try:
        sys.modules.pop("drivers.sensors.RealsenseCamera", None)
        return importlib.import_module("drivers.sensors.RealsenseCamera")
    finally:
        if previous is None:
            sys.modules.pop("pyrealsense2", None)
        else:
            sys.modules["pyrealsense2"] = previous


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

    # Solid blue in BGR order (B=255, G=0, R=0) -> should decode as RGB (0, 0, 255).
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

    points = Mock()
    points.export_to_ply.side_effect = lambda path, _cf: Path(path).write_text("ply\n")

    pipe = Mock()
    cam = module.RealsenseCam(controllerPipe=pipe, width=16, height=16, fps=30)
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
