"""Unit tests for NumPy + trimesh RealSense D401/D405 point-cloud, PLY, and telemetry helpers."""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pytest
import trimesh

from helpers.realsense_geometry import (
    build_and_write_binary_ply,
    build_point_cloud,
    colorize_depth_metric_rgb,
    compute_depth_telemetry,
    parse_xy_bounds_env,
)
from tools.realsense_diag import (
    evaluate_scan_health,
    format_health_report,
)


def _make_plane_grid(
    height: int = 20,
    width: int = 20,
    *,
    depth_m: float = 0.210,
    dtype: type[np.floating] = np.float32,
) -> np.ndarray:
    """Synthesize a camera-frame (H, W, 3) grid on a flat plane at depth_m."""
    ys = np.linspace(-0.08, 0.08, height, dtype=dtype)
    xs = np.linspace(-0.12, 0.12, width, dtype=dtype)
    xg, yg = np.meshgrid(xs, ys)
    zg = np.full((height, width), depth_m, dtype=dtype)
    return np.stack((xg, yg, zg), axis=2)


def _read_ply_header(path: Path) -> str:
    raw = path.read_bytes()
    marker = b"end_header\n"
    return raw[: raw.index(marker)].decode("ascii")


def test_colorize_depth_metric_rgb_maps_window_and_paints_invalid_black():
    # depth_scale = 0.0001 m (0.1 mm): 0.08 m -> 800, 0.23 m -> 2300, 0.38 m -> 3800
    depth = np.array([[0, 500, 800, 2300, 3800, 5000]], dtype=np.uint16)
    rgb = colorize_depth_metric_rgb(
        depth, depth_scale=0.0001, min_depth_m=0.08, max_depth_m=0.38
    )

    assert rgb.shape == (1, 6, 3)
    assert rgb.dtype == np.uint8
    # z=0, below min (0.05m), and above max (0.50m) must all be pure black (0, 0, 0).
    assert tuple(int(c) for c in rgb[0, 0]) == (0, 0, 0)
    assert tuple(int(c) for c in rgb[0, 1]) == (0, 0, 0)
    assert tuple(int(c) for c in rgb[0, 5]) == (0, 0, 0)
    # 0.08m maps to index 1 (deep blue), 0.23m midpoint maps near green/yellow, 0.38m -> index 255 (dark red).
    assert rgb[0, 2, 2] > 120 and rgb[0, 2, 0] == 0
    assert rgb[0, 3, 1] > 200
    assert tuple(int(c) for c in rgb[0, 4]) == (128, 0, 0)


def test_build_and_write_binary_ply_clips_outliers_flips_axes_and_centers_cloud(tmp_path):
    h, w = 20, 20
    xs = np.linspace(-0.04, 0.04, w, dtype=np.float32)
    ys = np.linspace(-0.04, 0.04, h, dtype=np.float32)
    xg, yg = np.meshgrid(xs, ys)
    zg = np.full((h, w), 0.305, dtype=np.float32)

    # Raise left half by 6 cm closer to camera (smaller camera Z => higher +Z after flip).
    zg[:, :10] = 0.245
    # Inject rogue far stereo-mismatch outlier (Z = 5.0 m), zero depth, and NaN.
    zg[0, 0] = 5.0
    zg[0, 1] = 0.0
    zg[0, 2] = float("nan")

    verts = np.stack((xg, yg, zg), axis=2)
    rgb = np.full((h, w, 3), (10, 120, 220), dtype=np.uint8)

    ply_path = tmp_path / "cloud.ply"
    point_count = build_and_write_binary_ply(verts, rgb, ply_path)
    assert point_count == h * w - 3

    header = _read_ply_header(ply_path)
    assert "format binary_little_endian 1.0" in header
    assert "element face" not in header
    assert "property float nx" not in header

    loaded = trimesh.load(ply_path, process=False)
    assert isinstance(loaded, trimesh.PointCloud)
    assert len(loaded.vertices) == point_count
    assert np.all(loaded.colors[:, :3] == np.array([10, 120, 220], dtype=np.uint8))

    xyz = np.asarray(loaded.vertices, dtype=np.float64)
    # Closer left half must have strictly higher +Z than farther right half (6 cm step).
    assert (float(np.max(xyz[:, 2])) - float(np.min(xyz[:, 2]))) == pytest.approx(0.060, abs=1e-4)
    assert np.all(np.abs(np.median(xyz, axis=0)) < 1e-4)
    left_z = xyz[xyz[:, 0] < -0.01, 2]
    right_z = xyz[xyz[:, 0] > 0.01, 2]
    assert float(np.mean(left_z) - np.mean(right_z)) == pytest.approx(0.060, abs=1e-4)


def test_build_and_write_binary_ply_handles_empty_point_cloud(tmp_path):
    empty_verts = np.zeros((8, 8, 3), dtype=np.float32)
    rgb = np.full((8, 8, 3), (12, 34, 56), dtype=np.uint8)
    empty_ply = tmp_path / "empty.ply"

    point_count = build_and_write_binary_ply(empty_verts, rgb, empty_ply)
    assert point_count == 0
    assert empty_ply.stat().st_size > 0
    header = _read_ply_header(empty_ply)
    assert "format binary_little_endian 1.0" in header
    assert "element vertex 0" in header
    assert "element face" not in header


def test_build_and_write_binary_ply_centers_median_and_applies_wall_masking(tmp_path):
    verts = _make_plane_grid(20, 20, depth_m=0.305)
    rgb = np.full((20, 20, 3), 200, dtype=np.uint8)

    ply_centered = tmp_path / "centered.ply"
    centered_count = build_and_write_binary_ply(verts, rgb, ply_centered)
    loaded_centered = trimesh.load(ply_centered, process=False)
    median_centered = np.median(np.asarray(loaded_centered.vertices), axis=0)
    assert np.all(np.abs(median_centered) < 1e-4)

    ply_radius = tmp_path / "radius.ply"
    radius_count = build_and_write_binary_ply(verts, rgb, ply_radius, bin_radius_m=0.05)
    assert 0 < radius_count < centered_count
    loaded_radius = trimesh.load(ply_radius, process=False)
    xy_radius = np.asarray(loaded_radius.vertices)[:, :2]
    assert float(np.max(np.hypot(xy_radius[:, 0], xy_radius[:, 1]))) <= 0.055

    ply_box = tmp_path / "box.ply"
    box_count = build_and_write_binary_ply(
        verts, rgb, ply_box, xy_bounds_m=(-0.04, 0.04, -0.03, 0.03)
    )
    assert 0 < box_count < centered_count


def test_parse_xy_bounds_env_and_telemetry_and_diag_report():
    assert parse_xy_bounds_env("-0.12, 0.12, -0.10, 0.10") == (-0.12, 0.12, -0.10, 0.10)
    assert parse_xy_bounds_env("bad") is None
    assert parse_xy_bounds_env("0.2,0.1,-0.1,0.1") is None

    depth_m = np.full((20, 20), 0.28, dtype=np.float64)
    depth_m[:10, :] = 0.0
    tel = compute_depth_telemetry(depth_m)
    assert 0.35 <= tel.valid_roi_ratio <= 0.65
    assert tel.median_depth_m == pytest.approx(0.28)

    # Raw uint16 depth with explicit depth_scale produces identical ROI metrics.
    depth_raw = np.full((20, 20), 2800, dtype=np.uint16)
    depth_raw[:10, :] = 0
    tel_raw = compute_depth_telemetry(depth_raw, depth_scale=0.0001)
    assert tel_raw.valid_roi_ratio == pytest.approx(tel.valid_roi_ratio)
    assert tel_raw.median_depth_m == pytest.approx(0.28)

    with pytest.raises(ValueError, match="depth_scale"):
        compute_depth_telemetry(depth_raw, depth_scale=0.0)

    verts = _make_plane_grid(20, 30, depth_m=0.210, dtype=np.float32)
    rgb = np.full((20, 30, 3), 200, dtype=np.uint8)
    depth_raw_good = np.full((20, 30), 2100, dtype=np.uint16)

    cloud = build_point_cloud(verts, rgb)
    assert isinstance(cloud, trimesh.PointCloud)
    assert len(cloud.vertices) == 600

    health_pass = evaluate_scan_health(verts, rgb, depth_raw_good, depth_scale=0.0001)
    assert health_pass.passed is True
    assert health_pass.valid_roi_ratio == pytest.approx(1.0)
    assert health_pass.median_depth_m == pytest.approx(0.210)
    assert health_pass.point_count == len(cloud.vertices)
    assert health_pass.cloud_extents_m is not None

    text = format_health_report(health_pass)
    assert "PASS" in text
    assert "roi_fill_rate" in text
    assert "point_cloud" in text
    assert "cloud_extents_m" in text

    # Failing scan: empty depth -> zero valid points and None extents (must not crash on PointCloud.extents)
    empty_verts = np.zeros((20, 30, 3), dtype=np.float32)
    depth_raw_bad = np.zeros((20, 30), dtype=np.uint16)
    health_fail = evaluate_scan_health(empty_verts, rgb, depth_raw_bad, depth_scale=0.0001)
    assert health_fail.passed is False
    assert health_fail.point_count == 0
    assert health_fail.cloud_extents_m is None
    assert "FAIL" in format_health_report(health_fail)
