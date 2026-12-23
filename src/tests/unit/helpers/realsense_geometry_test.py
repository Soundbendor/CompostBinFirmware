"""Unit tests for pure-NumPy RealSense D401 geometry, binary PLY, and SE(3) extrinsics helpers."""

from __future__ import annotations

import math
from pathlib import Path
import struct

import numpy as np
import pytest

from helpers.realsense_geometry import (
    ExtrinsicsCalibration,
    build_and_write_binary_ply,
    build_floor_level_rotation,
    colorize_depth_metric_rgb,
    compute_depth_telemetry,
    decode_extrinsics_backup_tag,
    encode_extrinsics_backup_tag,
    extrinsics_path,
    fit_floor_plane_extrinsics,
    load_extrinsics,
    parse_xy_bounds_env,
    resolve_extrinsics,
    save_extrinsics_atomic,
    validate_rotation_matrix,
)
from tools.realsense_diag import (
    build_diagnostic_report,
    compute_vertex_bbox_summary,
    format_human_report,
)


def _make_plane_grid(
    height: int = 40,
    width: int = 60,
    *,
    floor_distance_m: float = 0.305,
    pitch_deg: float = 0.0,
    roll_deg: float = 0.0,
    noise_std_m: float = 0.0,
    rng_seed: int = 0,
) -> np.ndarray:
    """Synthesize a camera-frame (H, W, 3) grid on a tilted plane at floor_distance_m."""
    ys = np.linspace(-0.08, 0.08, height)
    xs = np.linspace(-0.12, 0.12, width)
    xg, yg = np.meshgrid(xs, ys)

    pitch = math.radians(pitch_deg)
    roll = math.radians(roll_deg)
    # Normal oriented toward camera: approximately (0, 0, -1).
    nx = math.sin(roll) * math.cos(pitch)
    ny = math.sin(pitch)
    nz = -math.cos(pitch) * math.cos(roll)
    normal = np.array([nx, ny, nz], dtype=np.float64)
    normal /= np.linalg.norm(normal)

    # Plane equation: normal . p + floor_distance_m = 0  =>  z = -(nx*x + ny*y + d) / nz
    zg = -(normal[0] * xg + normal[1] * yg + floor_distance_m) / normal[2]
    if noise_std_m > 0.0:
        rng = np.random.default_rng(rng_seed)
        zg = zg + rng.normal(0.0, noise_std_m, size=zg.shape)

    return np.stack((xg, yg, zg), axis=2)


def _parse_binary_ply(path: Path):
    raw = path.read_bytes()
    marker = b"end_header\n"
    idx = raw.index(marker)
    header_text = raw[:idx].decode("ascii")
    body = raw[idx + len(marker) :]

    vertex_count = 0
    face_count = 0
    for line in header_text.splitlines():
        if line.startswith("element vertex "):
            vertex_count = int(line.split()[-1])
        elif line.startswith("element face "):
            face_count = int(line.split()[-1])

    vertex_dtype = np.dtype(
        [
            ("x", "<f4"),
            ("y", "<f4"),
            ("z", "<f4"),
            ("nx", "<f4"),
            ("ny", "<f4"),
            ("nz", "<f4"),
            ("red", "u1"),
            ("green", "u1"),
            ("blue", "u1"),
        ]
    )
    face_dtype = np.dtype(
        [("count", "u1"), ("i0", "<i4"), ("i1", "<i4"), ("i2", "<i4")]
    )

    v_bytes = vertex_count * vertex_dtype.itemsize
    f_bytes = face_count * face_dtype.itemsize
    assert len(body) == v_bytes + f_bytes

    verts = np.frombuffer(body[:v_bytes], dtype=vertex_dtype)
    faces = np.frombuffer(body[v_bytes:], dtype=face_dtype)
    return header_text, verts, faces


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


def test_build_floor_level_rotation_is_proper_so3_and_aligns_normal():
    normal = np.array([0.05, -0.07, -0.996], dtype=np.float64)
    normal /= np.linalg.norm(normal)

    R = build_floor_level_rotation(normal)
    assert validate_rotation_matrix(R)
    assert np.allclose(R.T @ R, np.eye(3), atol=1e-9)
    assert math.isclose(float(np.linalg.det(R)), 1.0, abs_tol=1e-9)
    assert np.allclose(R @ normal, np.array([0.0, 0.0, 1.0]), atol=1e-9)


def test_fit_floor_plane_extrinsics_levels_tilted_floor_and_rejects_outliers():
    verts = _make_plane_grid(
        40,
        60,
        floor_distance_m=0.305,
        pitch_deg=4.0,
        roll_deg=3.0,
        noise_std_m=0.0005,
        rng_seed=7,
    )
    # Inject 4% specular glare outlier spikes inside the floor ROI.
    verts[15:18, 22:26, 2] = 0.14

    result = fit_floor_plane_extrinsics(verts)

    assert result.passed is True
    assert all(result.checks.values())
    assert result.calibration is not None
    assert result.valid_roi_ratio == pytest.approx(1.0)
    assert result.inlier_ratio >= 0.90
    assert result.plane_rms_mm <= 1.0
    assert result.floor_distance_m == pytest.approx(0.305, abs=0.002)
    assert result.tilt_deg == pytest.approx(5.0, abs=0.2)

    # Verify rigid transform levels floor points to Z_bin ~= 0 and raises a 4-inch
    # pile point along the floor normal to Z_bin ~= +0.1016 m with zero metric distortion.
    cal = result.calibration
    p_floor = verts[20, 30]
    p_floor_bin = cal.R @ p_floor + cal.t_m
    assert abs(p_floor_bin[2]) < 0.002

    normal_cam = cal.R[2]  # 3rd row of R is unit normal pointing toward camera
    p_pile = p_floor + 0.1016 * normal_cam
    p_pile_bin = cal.R @ p_pile + cal.t_m
    assert p_pile_bin[2] == pytest.approx(0.1016, abs=0.002)
    assert np.linalg.norm(p_pile_bin - p_floor_bin) == pytest.approx(0.1016, abs=1e-6)


def test_fit_floor_plane_extrinsics_fails_health_gates_on_bad_floors():
    # 1. Low fill rate (glossy/blank plastic dropouts -> z = 0)
    sparse = _make_plane_grid(40, 60, floor_distance_m=0.305)
    sparse[:, :35, 2] = 0.0
    res_sparse = fit_floor_plane_extrinsics(sparse)
    assert res_sparse.passed is False
    assert res_sparse.checks["valid_roi_ratio"] is False

    # 2. Out-of-bounds floor distance (e.g., compost pile or weight inside bin at 0.14 m)
    filled_bin = _make_plane_grid(40, 60, floor_distance_m=0.14)
    res_filled = fit_floor_plane_extrinsics(filled_bin)
    assert res_filled.passed is False
    assert res_filled.checks["floor_distance_m"] is False
    assert res_filled.checks["tilt_deg"] is True

    # 3. Excessive tilt (lid ajar at 18 deg)
    ajar = _make_plane_grid(40, 60, floor_distance_m=0.217, pitch_deg=18.0)
    res_ajar = fit_floor_plane_extrinsics(ajar)
    assert res_ajar.passed is False
    assert res_ajar.checks["floor_distance_m"] is True
    assert res_ajar.checks["tilt_deg"] is False

    # 4. Excessive surface chatter / noise (> 2.0 mm RMS)
    noisy = _make_plane_grid(40, 60, floor_distance_m=0.305, noise_std_m=0.004, rng_seed=3)
    res_noisy = fit_floor_plane_extrinsics(noisy)
    assert res_noisy.passed is False
    assert (res_noisy.checks["plane_rms_mm"] is False) or (
        res_noisy.checks["inlier_ratio"] is False
    )


def test_build_and_write_binary_ply_clips_outliers_caps_edges_and_applies_extrinsics(tmp_path):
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

    floor_only = _make_plane_grid(40, 60, floor_distance_m=0.305)
    cal = fit_floor_plane_extrinsics(floor_only).calibration
    assert cal is not None

    ply_path = tmp_path / "mesh.ply"
    stats = build_and_write_binary_ply(
        verts, rgb, ply_path, extrinsics=cal, max_edge_m=0.018
    )

    assert stats.used_extrinsics is True
    assert stats.vertex_count > 0
    assert stats.face_count > 0
    # Far outlier (Z=5.0m) and isolated floating speckle must NOT inflate bbox.
    assert stats.bbox_min is not None and stats.bbox_max is not None
    assert stats.bbox_min[2] == pytest.approx(0.0, abs=0.002)
    assert stats.bbox_max[2] == pytest.approx(0.060, abs=0.002)

    header, v_arr, f_arr = _parse_binary_ply(ply_path)
    assert "format binary_little_endian 1.0" in header
    assert "property float nx" in header
    assert len(v_arr) == stats.vertex_count
    assert len(f_arr) == stats.face_count
    assert np.all(f_arr["count"] == 3)

    # Every emitted triangle must strictly obey the 18 mm edge length cap.
    xyz = np.column_stack((v_arr["x"], v_arr["y"], v_arr["z"]))
    p0 = xyz[f_arr["i0"]]
    p1 = xyz[f_arr["i1"]]
    p2 = xyz[f_arr["i2"]]
    assert np.max(np.linalg.norm(p1 - p0, axis=1)) <= 0.0181
    assert np.max(np.linalg.norm(p2 - p1, axis=1)) <= 0.0181
    assert np.max(np.linalg.norm(p0 - p2, axis=1)) <= 0.0181

    # Normals should be unit-length and point upward (+Z).
    normals = np.column_stack((v_arr["nx"], v_arr["ny"], v_arr["nz"]))
    assert np.allclose(np.linalg.norm(normals, axis=1), 1.0, atol=1e-4)
    assert np.all(normals[:, 2] > 0.99)


def test_build_and_write_binary_ply_uncalibrated_fallback_and_wall_masking(tmp_path):
    verts = _make_plane_grid(20, 20, floor_distance_m=0.305)
    rgb = np.full((20, 20, 3), 200, dtype=np.uint8)

    ply_uncal = tmp_path / "uncal.ply"
    stats_uncal = build_and_write_binary_ply(verts, rgb, ply_uncal, extrinsics=None)
    assert stats_uncal.used_extrinsics is False
    assert stats_uncal.bbox_median is not None
    assert all(abs(c) < 1e-4 for c in stats_uncal.bbox_median)

    ply_masked = tmp_path / "masked.ply"
    stats_masked = build_and_write_binary_ply(
        verts, rgb, ply_masked, extrinsics=None, bin_radius_m=0.05
    )
    assert stats_masked.vertex_count < stats_uncal.vertex_count
    assert stats_masked.bbox_max is not None
    assert math.hypot(stats_masked.bbox_max[0], stats_masked.bbox_max[1]) <= 0.075


def test_extrinsics_persistence_and_balena_backup_tag_roundtrip(tmp_path, monkeypatch):
    verts = _make_plane_grid(40, 60, floor_distance_m=0.305, pitch_deg=3.0, roll_deg=-2.0)
    cal = fit_floor_plane_extrinsics(verts).calibration
    assert cal is not None

    cal_file = extrinsics_path(tmp_path)
    save_extrinsics_atomic(cal, cal_file)
    loaded = load_extrinsics(cal_file)
    assert loaded is not None
    assert np.allclose(loaded.R, cal.R, atol=1e-6)
    assert np.allclose(loaded.t_m, cal.t_m, atol=1e-6)
    assert loaded.floor_distance_m == pytest.approx(cal.floor_distance_m, abs=1e-5)

    # Compact backup tag encodes under 250 chars and decodes back to SO(3).
    encoded = encode_extrinsics_backup_tag(cal)
    assert len(encoded) < 250
    decoded = decode_extrinsics_backup_tag(encoded)
    assert decoded is not None
    assert validate_rotation_matrix(decoded.R)
    assert np.allclose(decoded.R, cal.R, atol=1e-4)
    assert np.allclose(decoded.t_m, cal.t_m, atol=1e-4)

    # Fallback recovery from openBalena tag persists locally.
    import httpx
    import drivers.BalenaTagReporter as tag_reporter

    tag_reporter._reset_for_tests()
    monkeypatch.setenv("BALENA_API_URL", "https://api.example.invalid")
    monkeypatch.setenv("BALENA_API_KEY", "fixture-token")
    monkeypatch.setenv("BALENA_DEVICE_UUID", "fixture-uuid")

    fresh_dir = tmp_path / "fresh"

    def ok_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/device"):
            return httpx.Response(200, json={"d": [{"id": 7}]})
        return httpx.Response(200, json={"d": [{"value": encoded}]})

    monkeypatch.setattr(
        tag_reporter,
        "_default_client_factory",
        lambda _key: httpx.Client(transport=httpx.MockTransport(ok_handler)),
    )
    try:
        recovered = resolve_extrinsics(fresh_dir, allow_balena_fallback=True)
        assert recovered is not None
        assert extrinsics_path(fresh_dir).is_file()

        # Failing openBalena tag read degrades cleanly to None.
        def failing_handler(_request: httpx.Request) -> httpx.Response:
            raise RuntimeError("Bearer fixture-secret-token")

        monkeypatch.setattr(
            tag_reporter,
            "_default_client_factory",
            lambda _key: httpx.Client(transport=httpx.MockTransport(failing_handler)),
        )
        missing_dir = tmp_path / "missing"
        assert resolve_extrinsics(missing_dir, allow_balena_fallback=True) is None
    finally:
        tag_reporter._reset_for_tests()


def test_parse_xy_bounds_env_and_telemetry_and_diag_report():
    assert parse_xy_bounds_env("-0.12, 0.12, -0.10, 0.10") == (-0.12, 0.12, -0.10, 0.10)
    assert parse_xy_bounds_env("bad") is None
    assert parse_xy_bounds_env("0.2,0.1,-0.1,0.1") is None

    depth_m = np.full((20, 20), 0.28, dtype=np.float64)
    depth_m[:10, :] = 0.0
    tel = compute_depth_telemetry(depth_m)
    assert 0.35 <= tel.valid_roi_ratio <= 0.65
    assert tel.median_depth_m == pytest.approx(0.28)

    verts = _make_plane_grid(40, 60, floor_distance_m=0.305)
    tare = fit_floor_plane_extrinsics(verts)
    bbox = compute_vertex_bbox_summary(verts, extrinsics=tare.calibration)
    report = build_diagnostic_report(tare, bbox)
    text = format_human_report(report)
    assert "PASS" in text
    assert "valid_roi_ratio" in text
    assert "bin_bbox" in text
