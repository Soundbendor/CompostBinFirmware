"""Unit tests for NumPy + trimesh RealSense D401/D405 geometry, binary PLY, and telemetry helpers."""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pytest
import trimesh

from helpers.realsense_geometry import (
    build_and_write_binary_ply,
    center_vertices_for_display,
    colorize_depth_metric_rgb,
    compute_depth_telemetry,
    parse_xy_bounds_env,
)
from tools.realsense_diag import (
    build_diagnostic_report,
    compute_vertex_bbox_summary,
    format_human_report,
)


def _make_plane_grid(
    height: int = 20,
    width: int = 20,
    *,
    depth_m: float = 0.210,
) -> np.ndarray:
    """Synthesize a camera-frame (H, W, 3) grid on a flat plane at depth_m."""
    ys = np.linspace(-0.08, 0.08, height)
    xs = np.linspace(-0.12, 0.12, width)
    xg, yg = np.meshgrid(xs, ys)
    zg = np.full((height, width), depth_m, dtype=np.float64)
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


def test_center_vertices_for_display_flips_axes_and_centers_median():
    verts = _make_plane_grid(12, 16, depth_m=0.210)
    # Raise left half by 4 cm closer to camera (smaller camera Z => higher +Z after flip).
    verts[:, :8, 2] = 0.170

    centered = center_vertices_for_display(verts)
    assert np.allclose(np.median(centered.reshape(-1, 3), axis=0), 0.0, atol=1e-9)
    # Closer surface must have strictly higher +Z than the farther floor.
    assert centered[6, 2, 2] > centered[6, 12, 2]
    assert (centered[6, 2, 2] - centered[6, 12, 2]) == pytest.approx(0.040, abs=1e-6)


def test_build_and_write_binary_ply_clips_outliers_caps_edges_and_centers_mesh(tmp_path):
    # Fine 4 mm grid so adjacent pixels satisfy the 18 mm edge threshold.
    h, w = 20, 20
    xs = np.linspace(-0.04, 0.04, w)
    ys = np.linspace(-0.04, 0.04, h)
    xg, yg = np.meshgrid(xs, ys)
    zg = np.full((h, w), 0.305, dtype=np.float64)

    # Raise left half by 6 cm (step cliff > 18 mm edge cap) to verify no curtain faces bridge it.
    zg[:, :10] = 0.245
    # Inject rogue far stereo-mismatch outlier at Z = 5.0 m.
    zg[0, 0] = 5.0
    # Inject detached single-pixel floating glare point inside [0.07, 0.45] but 8 cm off surface.
    zg[18, 18] = 0.12

    verts = np.stack((xg, yg, zg), axis=2)
    rgb = np.full((h, w, 3), (10, 120, 220), dtype=np.uint8)

    ply_path = tmp_path / "mesh.ply"
    stats = build_and_write_binary_ply(verts, rgb, ply_path, max_edge_m=0.018)

    assert stats.vertex_count > 0
    assert stats.face_count > 0
    # Far outlier (Z=5.0m) and isolated floating speckle must NOT inflate bbox.
    assert stats.bbox_min is not None and stats.bbox_max is not None
    assert (stats.bbox_max[2] - stats.bbox_min[2]) == pytest.approx(0.060, abs=0.002)

    header = _read_ply_header(ply_path)
    assert "format binary_little_endian 1.0" in header
    assert "property float nx" in header

    loaded = trimesh.load(ply_path, process=False)
    assert isinstance(loaded, trimesh.Trimesh)
    assert len(loaded.vertices) == stats.vertex_count
    assert len(loaded.faces) == stats.face_count
    assert np.all(loaded.visual.vertex_colors[:, :3] == np.array([10, 120, 220], dtype=np.uint8))

    # Every emitted triangle must strictly obey the 18 mm edge length cap.
    xyz = np.asarray(loaded.vertices, dtype=np.float64)
    faces = np.asarray(loaded.faces, dtype=np.int32)
    p0 = xyz[faces[:, 0]]
    p1 = xyz[faces[:, 1]]
    p2 = xyz[faces[:, 2]]
    assert np.max(np.linalg.norm(p1 - p0, axis=1)) <= 0.0181
    assert np.max(np.linalg.norm(p2 - p1, axis=1)) <= 0.0181
    assert np.max(np.linalg.norm(p0 - p2, axis=1)) <= 0.0181

    # Normals should be unit-length and point upward (+Z).
    normals = np.asarray(loaded.vertex_normals, dtype=np.float64)
    assert np.allclose(np.linalg.norm(normals, axis=1), 1.0, atol=1e-4)
    assert np.all(normals[:, 2] > 0.99)


def test_build_and_write_binary_ply_handles_empty_and_zero_face_meshes(tmp_path):
    # 1. Completely empty frame (all depths outside [min_depth_m, max_depth_m])
    empty_verts = np.zeros((8, 8, 3), dtype=np.float64)
    rgb = np.full((8, 8, 3), (12, 34, 56), dtype=np.uint8)
    empty_ply = tmp_path / "empty.ply"
    empty_stats = build_and_write_binary_ply(empty_verts, rgb, empty_ply)
    assert empty_stats.vertex_count == 0
    assert empty_stats.face_count == 0
    assert empty_stats.bbox_min is None
    assert empty_ply.stat().st_size > 0
    assert "format binary_little_endian 1.0" in _read_ply_header(empty_ply)

    # 2. Valid points spaced wider than max_edge_m -> 0 faces, retains valid vertices
    sparse_verts = _make_plane_grid(6, 6, depth_m=0.305)
    sparse_rgb = np.full((6, 6, 3), (90, 80, 70), dtype=np.uint8)
    sparse_ply = tmp_path / "sparse.ply"
    sparse_stats = build_and_write_binary_ply(
        sparse_verts, sparse_rgb, sparse_ply, max_edge_m=0.001
    )
    assert sparse_stats.vertex_count == 36
    assert sparse_stats.face_count == 0
    assert sparse_stats.bbox_min is not None and sparse_stats.bbox_max is not None
    assert sparse_ply.stat().st_size > 0
    sparse_header = _read_ply_header(sparse_ply)
    assert "format binary_little_endian 1.0" in sparse_header
    assert "property float nx" not in sparse_header


def test_build_and_write_binary_ply_centers_median_and_applies_wall_masking(tmp_path):
    verts = _make_plane_grid(20, 20, depth_m=0.305)
    rgb = np.full((20, 20, 3), 200, dtype=np.uint8)

    ply_centered = tmp_path / "centered.ply"
    stats_centered = build_and_write_binary_ply(verts, rgb, ply_centered)
    assert stats_centered.bbox_median is not None
    assert all(abs(c) < 1e-4 for c in stats_centered.bbox_median)

    ply_masked = tmp_path / "masked.ply"
    stats_masked = build_and_write_binary_ply(
        verts, rgb, ply_masked, bin_radius_m=0.05
    )
    assert stats_masked.vertex_count < stats_centered.vertex_count
    assert stats_masked.bbox_max is not None
    assert math.hypot(stats_masked.bbox_max[0], stats_masked.bbox_max[1]) <= 0.075


def test_parse_xy_bounds_env_and_telemetry_and_diag_report():
    assert parse_xy_bounds_env("-0.12, 0.12, -0.10, 0.10") == (-0.12, 0.12, -0.10, 0.10)
    assert parse_xy_bounds_env("bad") is None
    assert parse_xy_bounds_env("0.2,0.1,-0.1,0.1") is None

    depth_m = np.full((20, 20), 0.28, dtype=np.float64)
    depth_m[:10, :] = 0.0
    tel = compute_depth_telemetry(depth_m)
    assert 0.35 <= tel.valid_roi_ratio <= 0.65
    assert tel.median_depth_m == pytest.approx(0.28)

    verts = _make_plane_grid(20, 30, depth_m=0.210)
    good_tel = compute_depth_telemetry(verts[:, :, 2])
    bbox = compute_vertex_bbox_summary(verts)
    report = build_diagnostic_report(good_tel, bbox)
    text = format_human_report(report)
    assert "PASS" in text
    assert "valid_roi_ratio" in text
    assert "median_depth_m" in text
    assert "centered_bbox" in text
