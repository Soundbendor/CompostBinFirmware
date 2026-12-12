"""
Pure-NumPy geometry, binary PLY mesh construction, depth visualization, and
empty-bin SE(3) extrinsic floor-plane calibration helpers for Intel RealSense D401.

This module intentionally avoids importing pyrealsense2 so workstation unit tests
and offline tools can run deterministically without camera hardware.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import math
import os
from pathlib import Path
import tempfile
from typing import Any, Callable, Mapping

import numpy as np

# Physical depth window for the enclosed Smart Compost Bin (empty floor ~0.305 m,
# 4-inch pile ~0.203 m, D401 848x480 Min-Z = 0.070 m).
DEFAULT_MIN_DEPTH_M = 0.07
DEFAULT_MAX_DEPTH_M = 0.45
DEFAULT_DEPTH_VIZ_MIN_M = 0.08
DEFAULT_DEPTH_VIZ_MAX_M = 0.38
DEFAULT_MAX_EDGE_M = 0.018

DEFAULT_AE_ROI_FRACTION = 0.55
DEFAULT_FLOOR_ROI_FRACTION = 0.50

# Bare-floor extrinsic tare health thresholds (docs/plans/realsense_calibration.md §5.3,
# tuned to cover both ~8.5 in / 0.217 m inner-liner clearance and deeper ~12 in bins).
HEALTH_MIN_VALID_ROI_RATIO = 0.85
HEALTH_MIN_INLIER_RATIO = 0.85
HEALTH_MAX_PLANE_RMS_MM = 2.0
HEALTH_MIN_FLOOR_DISTANCE_M = 0.18
HEALTH_MAX_FLOOR_DISTANCE_M = 0.36
HEALTH_MAX_TILT_DEG = 12.0

# Runtime capture health warning threshold (docs/plans/realsense_calibration.md §4.5).
CAPTURE_LOW_FILL_WARNING_RATIO = 0.50

DEFAULT_RANSAC_INLIER_THRESHOLD_M = 0.004
DEFAULT_RANSAC_ITERATIONS = 100

CALIBRATION_SUBDIR = "calibration"
EXTRINSICS_FILENAME = "realsense_extrinsics.json"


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


JET_LUT_RGB = _build_jet_lut_rgb()


@dataclass(frozen=True)
class ExtrinsicsCalibration:
    """Rigid SE(3) transform mapping D401 camera coordinates into floor-leveled bin coordinates."""

    R: np.ndarray
    t_m: np.ndarray
    floor_distance_m: float
    tilt_deg: float
    valid_roi_ratio: float
    inlier_ratio: float
    plane_rms_mm: float
    calibrated_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "R": [[float(v) for v in row] for row in self.R],
            "t_m": [float(v) for v in self.t_m],
            "floor_distance_m": round(float(self.floor_distance_m), 6),
            "tilt_deg": round(float(self.tilt_deg), 4),
            "valid_roi_ratio": round(float(self.valid_roi_ratio), 4),
            "inlier_ratio": round(float(self.inlier_ratio), 4),
            "plane_rms_mm": round(float(self.plane_rms_mm), 4),
            "calibrated_at_utc": str(self.calibrated_at_utc),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "ExtrinsicsCalibration":
        R = np.asarray(payload["R"], dtype=np.float64)
        t_m = np.asarray(payload["t_m"], dtype=np.float64)
        if not validate_rotation_matrix(R):
            raise ValueError("Invalid SO(3) rotation matrix R in extrinsics payload")
        if t_m.shape != (3,) or not np.all(np.isfinite(t_m)):
            raise ValueError("Invalid translation vector t_m in extrinsics payload")

        floor_distance_m = float(payload["floor_distance_m"])
        tilt_deg = float(payload["tilt_deg"])
        valid_roi_ratio = float(payload.get("valid_roi_ratio", 0.0))
        inlier_ratio = float(payload.get("inlier_ratio", 0.0))
        plane_rms_mm = float(payload.get("plane_rms_mm", 0.0))
        calibrated_at_utc = str(payload.get("calibrated_at_utc", ""))

        for name, val in (
            ("floor_distance_m", floor_distance_m),
            ("tilt_deg", tilt_deg),
            ("valid_roi_ratio", valid_roi_ratio),
            ("inlier_ratio", inlier_ratio),
            ("plane_rms_mm", plane_rms_mm),
        ):
            if not math.isfinite(val):
                raise ValueError(f"Non-finite {name} in extrinsics payload")

        return cls(
            R=R,
            t_m=t_m,
            floor_distance_m=floor_distance_m,
            tilt_deg=tilt_deg,
            valid_roi_ratio=valid_roi_ratio,
            inlier_ratio=inlier_ratio,
            plane_rms_mm=plane_rms_mm,
            calibrated_at_utc=calibrated_at_utc,
        )


@dataclass(frozen=True)
class FloorTareResult:
    """Result of an empty-bin RANSAC + SVD extrinsic floor tare and health gate."""

    passed: bool
    checks: dict[str, bool]
    failure_reasons: list[str]
    calibration: ExtrinsicsCalibration | None
    valid_roi_ratio: float
    inlier_ratio: float
    plane_rms_mm: float
    floor_distance_m: float
    tilt_deg: float


@dataclass(frozen=True)
class DepthTelemetry:
    """Per-capture depth fill-rate and median range metrics on the central ROI."""

    valid_roi_ratio: float
    median_depth_m: float | None
    valid_pixel_count: int
    roi_pixel_count: int


@dataclass(frozen=True)
class MeshStats:
    """Summary geometry statistics of an exported binary PLY mesh."""

    vertex_count: int
    face_count: int
    bbox_min: tuple[float, float, float] | None
    bbox_median: tuple[float, float, float] | None
    bbox_max: tuple[float, float, float] | None
    used_extrinsics: bool


def validate_rotation_matrix(R: np.ndarray, *, tol: float = 1e-3) -> bool:
    """Return True when R is a finite 3x3 proper rotation matrix in SO(3)."""
    arr = np.asarray(R, dtype=np.float64)
    if arr.shape != (3, 3) or not np.all(np.isfinite(arr)):
        return False
    orth_err = float(np.max(np.abs(arr.T @ arr - np.eye(3))))
    det = float(np.linalg.det(arr))
    return orth_err <= tol and abs(det - 1.0) <= tol


def build_floor_level_rotation(normal_toward_camera: np.ndarray) -> np.ndarray:
    """
    Construct a proper rotation matrix R in SO(3) mapping the floor normal
    (oriented toward the camera, approximately (0, 0, -1)) onto +Z_bin = (0, 0, 1)
    while keeping camera +X (image right) aligned with +X_bin and camera -Y
    (image up) aligned with +Y_bin.
    """
    ez = np.asarray(normal_toward_camera, dtype=np.float64)
    norm = float(np.linalg.norm(ez))
    if not math.isfinite(norm) or norm < 1e-9:
        raise ValueError("Floor normal must be a non-zero finite vector")
    ez = ez / norm

    # Ensure normal points toward the camera (negative camera Z for a floor in front of lens).
    if ez[2] > 0.0:
        ez = -ez

    ux = np.array([1.0, 0.0, 0.0], dtype=np.float64)
    ex = ux - float(np.dot(ux, ez)) * ez
    ex_norm = float(np.linalg.norm(ex))
    if ex_norm < 1e-6:
        # Degenerate case where normal is parallel to camera X; fall back to camera -Y.
        uy = np.array([0.0, -1.0, 0.0], dtype=np.float64)
        ex = uy - float(np.dot(uy, ez)) * ez
        ex_norm = float(np.linalg.norm(ex))
    ex = ex / ex_norm

    ey = np.cross(ez, ex)
    ey = ey / float(np.linalg.norm(ey))

    R = np.vstack((ex, ey, ez))
    return R


def compute_roi_bounds(
    width: int, height: int, fraction: float
) -> tuple[int, int, int, int]:
    """
    Return centered integer (min_x, max_x, min_y, max_y) bounds covering
    ``fraction`` of width and height (max_x/max_y exclusive for slicing).
    """
    w = max(1, int(width))
    h = max(1, int(height))
    frac = max(0.05, min(1.0, float(fraction)))
    margin_x = int(round(w * (1.0 - frac) * 0.5))
    margin_y = int(round(h * (1.0 - frac) * 0.5))
    min_x = max(0, min(margin_x, w - 1))
    max_x = max(min_x + 1, w - margin_x)
    min_y = max(0, min(margin_y, h - 1))
    max_y = max(min_y + 1, h - margin_y)
    return min_x, max_x, min_y, max_y


def compute_depth_telemetry(
    depth_m_hw: np.ndarray,
    *,
    min_depth_m: float = DEFAULT_MIN_DEPTH_M,
    max_depth_m: float = DEFAULT_MAX_DEPTH_M,
    roi_fraction: float = DEFAULT_AE_ROI_FRACTION,
) -> DepthTelemetry:
    """Compute central-ROI valid depth fill ratio and median depth in meters."""
    depth = np.asarray(depth_m_hw, dtype=np.float64)
    if depth.ndim != 2 or depth.size == 0:
        return DepthTelemetry(0.0, None, 0, 0)

    h, w = depth.shape
    min_x, max_x, min_y, max_y = compute_roi_bounds(w, h, roi_fraction)
    roi = depth[min_y:max_y, min_x:max_x]
    roi_total = int(roi.size)
    if roi_total == 0:
        return DepthTelemetry(0.0, None, 0, 0)

    valid_mask = np.isfinite(roi) & (roi >= min_depth_m) & (roi <= max_depth_m)
    valid_count = int(valid_mask.sum())
    ratio = float(valid_count) / float(roi_total)
    median_m = float(np.median(roi[valid_mask])) if valid_count > 0 else None
    return DepthTelemetry(
        valid_roi_ratio=ratio,
        median_depth_m=median_m,
        valid_pixel_count=valid_count,
        roi_pixel_count=roi_total,
    )


def colorize_depth_metric_rgb(
    depth_image: np.ndarray,
    depth_scale: float,
    *,
    min_depth_m: float = DEFAULT_DEPTH_VIZ_MIN_M,
    max_depth_m: float = DEFAULT_DEPTH_VIZ_MAX_M,
) -> np.ndarray:
    """
    Map metric depth values in [min_depth_m, max_depth_m] linearly across Jet LUT
    indices [1..255] and paint invalid (z == 0 or out-of-window) pixels black (0, 0, 0).
    """
    raw = np.asarray(depth_image)
    if raw.ndim != 2:
        raise ValueError(f"Expected 2D depth image, got shape {raw.shape}")

    scale = float(depth_scale)
    if not math.isfinite(scale) or scale <= 0.0:
        raise ValueError(f"depth_scale must be positive and finite, got {depth_scale!r}")
    if max_depth_m <= min_depth_m:
        raise ValueError("max_depth_m must exceed min_depth_m")

    depth_m = raw.astype(np.float32) * np.float32(scale)
    valid = (raw > 0) & np.isfinite(depth_m) & (depth_m >= min_depth_m) & (depth_m <= max_depth_m)

    rgb = np.zeros((raw.shape[0], raw.shape[1], 3), dtype=np.uint8)
    if not np.any(valid):
        return rgb

    span = float(max_depth_m - min_depth_m)
    norm = (depth_m[valid] - np.float32(min_depth_m)) / np.float32(span)
    indices = np.clip(np.rint(norm * 254.0) + 1.0, 1, 255).astype(np.uint8)
    rgb[valid] = JET_LUT_RGB[indices]
    return rgb


def parse_xy_bounds_env(raw: str | None) -> tuple[float, float, float, float] | None:
    """Parse 'min_x,max_x,min_y,max_y' (meters) from an environment variable string."""
    if raw is None or not raw.strip():
        return None
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) != 4:
        logging.warning(
            "Invalid REALSENSE_XY_BOUNDS_M=%r (expected 'min_x,max_x,min_y,max_y'); disabling",
            raw,
        )
        return None
    try:
        min_x, max_x, min_y, max_y = (float(p) for p in parts)
    except ValueError:
        logging.warning("Non-numeric REALSENSE_XY_BOUNDS_M=%r; disabling", raw)
        return None
    if not all(math.isfinite(v) for v in (min_x, max_x, min_y, max_y)):
        logging.warning("Non-finite REALSENSE_XY_BOUNDS_M=%r; disabling", raw)
        return None
    if min_x >= max_x or min_y >= max_y:
        logging.warning(
            "Degenerate REALSENSE_XY_BOUNDS_M=%r (min must be < max); disabling", raw
        )
        return None
    return (min_x, max_x, min_y, max_y)


def transform_vertices_camera_to_bin(
    vertices_hw3: np.ndarray,
    *,
    extrinsics: ExtrinsicsCalibration | None = None,
    valid_mask: np.ndarray | None = None,
) -> tuple[np.ndarray, bool]:
    """
    Transform camera-frame vertices (H, W, 3) into bin-frame vertices:
    - When ``extrinsics`` is provided: rigid SE(3) p_bin = R @ p_cam + t_m where
      (0, 0, 0) is the empty bin floor center and +Z points straight up.
    - Otherwise (uncalibrated fallback): flip camera (x, y, z) -> (x, -y, -z)
      so +Z points up and subtract the valid-vertex median so meshes open centered.
    """
    verts = np.asarray(vertices_hw3, dtype=np.float64)
    if extrinsics is not None:
        transformed = np.einsum("hwj,ij->hwi", verts, extrinsics.R) + extrinsics.t_m
        return transformed, True

    transformed = verts.copy()
    transformed[:, :, 1] = -transformed[:, :, 1]
    transformed[:, :, 2] = -transformed[:, :, 2]

    mask = valid_mask
    if mask is None:
        mask = np.isfinite(transformed).all(axis=2) & (verts[:, :, 2] > 0.0)
    if np.any(mask):
        median = np.median(transformed[mask], axis=0)
        transformed = transformed - median
    return transformed, False


def apply_xy_wall_mask(
    transformed_hw3: np.ndarray,
    valid_mask: np.ndarray,
    *,
    bin_radius_m: float | None = None,
    xy_bounds_m: tuple[float, float, float, float] | None = None,
) -> np.ndarray:
    """Drop vertices outside an optional cylindrical radius or rectangular XY box."""
    mask = valid_mask.copy()
    if bin_radius_m is not None and math.isfinite(bin_radius_m) and bin_radius_m > 0.0:
        r2 = transformed_hw3[:, :, 0] ** 2 + transformed_hw3[:, :, 1] ** 2
        mask &= r2 <= (float(bin_radius_m) ** 2)
    if xy_bounds_m is not None:
        min_x, max_x, min_y, max_y = xy_bounds_m
        x = transformed_hw3[:, :, 0]
        y = transformed_hw3[:, :, 1]
        mask &= (x >= min_x) & (x <= max_x) & (y >= min_y) & (y <= max_y)
    return mask


def fit_floor_plane_extrinsics(
    vertices_hw3: np.ndarray,
    *,
    min_depth_m: float = DEFAULT_MIN_DEPTH_M,
    max_depth_m: float = DEFAULT_MAX_DEPTH_M,
    roi_fraction: float = DEFAULT_FLOOR_ROI_FRACTION,
    inlier_threshold_m: float = DEFAULT_RANSAC_INLIER_THRESHOLD_M,
    ransac_iterations: int = DEFAULT_RANSAC_ITERATIONS,
    rng_seed: int = 42,
    min_valid_roi_ratio: float = HEALTH_MIN_VALID_ROI_RATIO,
    min_inlier_ratio: float = HEALTH_MIN_INLIER_RATIO,
    max_plane_rms_mm: float = HEALTH_MAX_PLANE_RMS_MM,
    min_floor_distance_m: float = HEALTH_MIN_FLOOR_DISTANCE_M,
    max_floor_distance_m: float = HEALTH_MAX_FLOOR_DISTANCE_M,
    max_tilt_deg: float = HEALTH_MAX_TILT_DEG,
) -> FloorTareResult:
    """
    Fit the empty bin floor plane inside the central ROI using RANSAC + SVD
    refinement and evaluate the 4 automated bare-floor health checks.
    """
    verts = np.asarray(vertices_hw3, dtype=np.float64)
    if verts.ndim != 3 or verts.shape[2] != 3 or verts.shape[0] < 2 or verts.shape[1] < 2:
        return FloorTareResult(
            passed=False,
            checks={
                "valid_roi_ratio": False,
                "inlier_ratio": False,
                "plane_rms_mm": False,
                "floor_distance_m": False,
                "tilt_deg": False,
            },
            failure_reasons=["Invalid vertex grid shape for floor plane fit"],
            calibration=None,
            valid_roi_ratio=0.0,
            inlier_ratio=0.0,
            plane_rms_mm=float("inf"),
            floor_distance_m=0.0,
            tilt_deg=90.0,
        )

    h, w, _ = verts.shape
    min_x, max_x, min_y, max_y = compute_roi_bounds(w, h, roi_fraction)
    roi = verts[min_y:max_y, min_x:max_x, :]
    roi_pixels = int(roi.shape[0] * roi.shape[1])

    valid_mask = (
        np.isfinite(roi).all(axis=2)
        & (roi[:, :, 2] >= min_depth_m)
        & (roi[:, :, 2] <= max_depth_m)
    )
    pts = roi[valid_mask]
    valid_roi_ratio = float(len(pts)) / float(roi_pixels) if roi_pixels > 0 else 0.0

    if len(pts) < 3:
        return FloorTareResult(
            passed=False,
            checks={
                "valid_roi_ratio": False,
                "inlier_ratio": False,
                "plane_rms_mm": False,
                "floor_distance_m": False,
                "tilt_deg": False,
            },
            failure_reasons=[
                f"valid_roi_ratio={valid_roi_ratio:.3f} (< {min_valid_roi_ratio:.2f}); "
                f"insufficient valid floor points ({len(pts)})"
            ],
            calibration=None,
            valid_roi_ratio=valid_roi_ratio,
            inlier_ratio=0.0,
            plane_rms_mm=float("inf"),
            floor_distance_m=0.0,
            tilt_deg=90.0,
        )

    # Subsample for fast RANSAC hypothesis scoring when the ROI is large,
    # then evaluate final inliers on the entire valid point set.
    stride = max(1, len(pts) // 25000)
    sample_pts = pts[::stride]
    rng = np.random.default_rng(rng_seed)

    best_count = -1
    best_normal: np.ndarray | None = None
    best_d = 0.0
    n_sample = len(sample_pts)
    n_iters = max(1, int(ransac_iterations))

    for _ in range(n_iters):
        idx = rng.choice(n_sample, size=3, replace=False)
        p0, p1, p2 = sample_pts[idx[0]], sample_pts[idx[1]], sample_pts[idx[2]]
        normal = np.cross(p1 - p0, p2 - p0)
        norm = float(np.linalg.norm(normal))
        if norm < 1e-9:
            continue
        normal = normal / norm
        d = -float(np.dot(normal, p0))
        inlier_count = int(np.count_nonzero(np.abs(sample_pts @ normal + d) <= inlier_threshold_m))
        if inlier_count > best_count:
            best_count = inlier_count
            best_normal = normal
            best_d = d

    if best_normal is None:
        return FloorTareResult(
            passed=False,
            checks={
                "valid_roi_ratio": valid_roi_ratio >= min_valid_roi_ratio,
                "inlier_ratio": False,
                "plane_rms_mm": False,
                "floor_distance_m": False,
                "tilt_deg": False,
            },
            failure_reasons=["RANSAC failed to find a non-degenerate floor plane"],
            calibration=None,
            valid_roi_ratio=valid_roi_ratio,
            inlier_ratio=0.0,
            plane_rms_mm=float("inf"),
            floor_distance_m=0.0,
            tilt_deg=90.0,
        )

    # Collect full-set RANSAC inliers and refine plane via least-squares SVD.
    ransac_inliers = pts[np.abs(pts @ best_normal + best_d) <= inlier_threshold_m]
    if len(ransac_inliers) < 3:
        ransac_inliers = pts

    centroid = ransac_inliers.mean(axis=0)
    _, _, vh = np.linalg.svd(ransac_inliers - centroid, full_matrices=False)
    normal = vh[-1]
    normal = normal / float(np.linalg.norm(normal))
    if normal[2] > 0.0:
        normal = -normal
    d = -float(np.dot(normal, centroid))

    signed_err = pts @ normal + d
    inlier_mask = np.abs(signed_err) <= inlier_threshold_m
    inlier_pts = pts[inlier_mask]
    inlier_err = signed_err[inlier_mask]
    if len(inlier_pts) == 0:
        inlier_ratio = 0.0
        plane_rms_mm = float("inf")
        center_raw = centroid
    else:
        inlier_ratio = float(len(inlier_pts)) / float(len(pts))
        plane_rms_mm = float(np.sqrt(np.mean(inlier_err**2)) * 1000.0)
        center_raw = np.median(inlier_pts, axis=0)

    # Project floor median onto the fitted plane so Z_bin == 0.000 on the empty floor.
    floor_center = center_raw - float(np.dot(normal, center_raw) + d) * normal
    R = build_floor_level_rotation(normal)
    t_m = -(R @ floor_center)

    floor_distance_m = abs(d)
    tilt_deg = float(np.degrees(np.arccos(np.clip(-normal[2], -1.0, 1.0))))

    checks = {
        "valid_roi_ratio": valid_roi_ratio >= min_valid_roi_ratio,
        "inlier_ratio": inlier_ratio >= min_inlier_ratio,
        "plane_rms_mm": plane_rms_mm <= max_plane_rms_mm,
        "floor_distance_m": min_floor_distance_m <= floor_distance_m <= max_floor_distance_m,
        "tilt_deg": tilt_deg <= max_tilt_deg,
    }

    failure_reasons: list[str] = []
    if not checks["valid_roi_ratio"]:
        failure_reasons.append(
            f"valid_roi_ratio={valid_roi_ratio:.3f} < {min_valid_roi_ratio:.2f}"
        )
    if not checks["inlier_ratio"]:
        failure_reasons.append(
            f"inlier_ratio={inlier_ratio:.3f} < {min_inlier_ratio:.2f}"
        )
    if not checks["plane_rms_mm"]:
        failure_reasons.append(
            f"plane_rms_mm={plane_rms_mm:.2f} > {max_plane_rms_mm:.2f}"
        )
    if not checks["floor_distance_m"]:
        failure_reasons.append(
            f"floor_distance_m={floor_distance_m:.4f} (expected {min_floor_distance_m:.2f}-{max_floor_distance_m:.2f})"
        )
    if not checks["tilt_deg"]:
        failure_reasons.append(
            f"tilt_deg={tilt_deg:.2f} (> {max_tilt_deg:.1f})"
        )

    calibration = ExtrinsicsCalibration(
        R=R,
        t_m=t_m,
        floor_distance_m=floor_distance_m,
        tilt_deg=tilt_deg,
        valid_roi_ratio=valid_roi_ratio,
        inlier_ratio=inlier_ratio,
        plane_rms_mm=plane_rms_mm,
        calibrated_at_utc=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )

    return FloorTareResult(
        passed=all(checks.values()),
        checks=checks,
        failure_reasons=failure_reasons,
        calibration=calibration,
        valid_roi_ratio=valid_roi_ratio,
        inlier_ratio=inlier_ratio,
        plane_rms_mm=plane_rms_mm,
        floor_distance_m=floor_distance_m,
        tilt_deg=tilt_deg,
    )


def build_and_write_binary_ply(
    vertices_hw3: np.ndarray,
    rgb_hw3: np.ndarray,
    output_path: str | Path,
    *,
    min_depth_m: float = DEFAULT_MIN_DEPTH_M,
    max_depth_m: float = DEFAULT_MAX_DEPTH_M,
    max_edge_m: float = DEFAULT_MAX_EDGE_M,
    extrinsics: ExtrinsicsCalibration | None = None,
    bin_radius_m: float | None = None,
    xy_bounds_m: tuple[float, float, float, float] | None = None,
) -> MeshStats:
    """
    Build a floor-leveled (or median-centered fallback) triangle mesh with smooth
    per-vertex normals and a strict triangle edge-length cap, and write it as a
    standard little-endian binary PLY file.
    """
    verts = np.asarray(vertices_hw3, dtype=np.float64)
    rgb = np.asarray(rgb_hw3, dtype=np.uint8)
    if verts.ndim != 3 or verts.shape[2] != 3:
        raise ValueError(f"Expected vertices shape (H, W, 3), got {verts.shape}")
    if rgb.shape != verts.shape:
        raise ValueError(f"RGB shape {rgb.shape} does not match vertices shape {verts.shape}")

    h, w, _ = verts.shape
    valid = (
        np.isfinite(verts).all(axis=2)
        & (verts[:, :, 2] >= min_depth_m)
        & (verts[:, :, 2] <= max_depth_m)
    )

    transformed, used_extrinsics = transform_vertices_camera_to_bin(
        verts, extrinsics=extrinsics, valid_mask=valid
    )

    # Apply optional cylindrical / rectangular XY wall masking in bin coordinates.
    if bin_radius_m is not None or xy_bounds_m is not None:
        valid = apply_xy_wall_mask(
            transformed,
            valid,
            bin_radius_m=bin_radius_m,
            xy_bounds_m=xy_bounds_m,
        )
        # Re-center uncalibrated fallback after wall masking so (0, 0, 0) stays at the
        # median of the remaining interior vertices.
        if not used_extrinsics and np.any(valid):
            transformed = transformed - np.median(transformed[valid], axis=0)

    # Build grid triangles per 2x2 pixel cell with CCW winding (normals facing +Z).
    max_edge_sq = float(max_edge_m) ** 2
    grid_indices = np.arange(h * w, dtype=np.int32).reshape(h, w)

    tl_p = transformed[:-1, :-1]
    tr_p = transformed[:-1, 1:]
    bl_p = transformed[1:, :-1]
    br_p = transformed[1:, 1:]

    tl_v = valid[:-1, :-1]
    tr_v = valid[:-1, 1:]
    bl_v = valid[1:, :-1]
    br_v = valid[1:, 1:]

    tl_i = grid_indices[:-1, :-1]
    tr_i = grid_indices[:-1, 1:]
    bl_i = grid_indices[1:, :-1]
    br_i = grid_indices[1:, 1:]

    # Upper-left triangle: (tl, bl, tr)
    e_tl_bl = np.sum((tl_p - bl_p) ** 2, axis=2)
    e_bl_tr = np.sum((bl_p - tr_p) ** 2, axis=2)
    e_tr_tl = np.sum((tr_p - tl_p) ** 2, axis=2)
    tri1_mask = (
        tl_v
        & bl_v
        & tr_v
        & (e_tl_bl <= max_edge_sq)
        & (e_bl_tr <= max_edge_sq)
        & (e_tr_tl <= max_edge_sq)
    )

    # Lower-right triangle: (tr, bl, br)
    e_bl_br = np.sum((bl_p - br_p) ** 2, axis=2)
    e_br_tr = np.sum((br_p - tr_p) ** 2, axis=2)
    tri2_mask = (
        tr_v
        & bl_v
        & br_v
        & (e_bl_tr <= max_edge_sq)
        & (e_bl_br <= max_edge_sq)
        & (e_br_tr <= max_edge_sq)
    )

    tri1 = np.stack((tl_i[tri1_mask], bl_i[tri1_mask], tr_i[tri1_mask]), axis=1)
    tri2 = np.stack((tr_i[tri2_mask], bl_i[tri2_mask], br_i[tri2_mask]), axis=1)
    raw_faces = np.concatenate((tri1, tri2), axis=0) if (len(tri1) or len(tri2)) else np.empty((0, 3), dtype=np.int32)

    flat_verts = transformed.reshape(-1, 3)
    flat_rgb = rgb.reshape(-1, 3)

    if len(raw_faces) > 0:
        # Keep only vertices referenced by at least one valid triangle so isolated
        # glare speckles cannot float detached outside the surface and skew AABB.
        used_mask = np.zeros(h * w, dtype=bool)
        used_mask[raw_faces[:, 0]] = True
        used_mask[raw_faces[:, 1]] = True
        used_mask[raw_faces[:, 2]] = True
    else:
        used_mask = valid.reshape(-1)

    compact_indices = np.full(h * w, -1, dtype=np.int32)
    kept_positions = np.flatnonzero(used_mask)
    compact_indices[kept_positions] = np.arange(len(kept_positions), dtype=np.int32)

    out_verts = flat_verts[kept_positions]
    out_rgb = flat_rgb[kept_positions]
    out_faces = compact_indices[raw_faces] if len(raw_faces) > 0 else np.empty((0, 3), dtype=np.int32)

    # Compute smooth area-weighted per-vertex normals.
    out_normals = np.zeros((len(out_verts), 3), dtype=np.float64)
    if len(out_faces) > 0:
        v0 = out_verts[out_faces[:, 0]]
        v1 = out_verts[out_faces[:, 1]]
        v2 = out_verts[out_faces[:, 2]]
        face_normals = np.cross(v1 - v0, v2 - v0)
        np.add.at(out_normals, out_faces[:, 0], face_normals)
        np.add.at(out_normals, out_faces[:, 1], face_normals)
        np.add.at(out_normals, out_faces[:, 2], face_normals)

    norms = np.linalg.norm(out_normals, axis=1)
    nonzero = norms > 1e-12
    out_normals[nonzero] /= norms[nonzero, np.newaxis]
    out_normals[~nonzero] = np.array([0.0, 0.0, 1.0], dtype=np.float64)

    # Pack little-endian binary PLY buffers.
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
    vertex_buf = np.empty(len(out_verts), dtype=vertex_dtype)
    if len(out_verts) > 0:
        vertex_buf["x"] = out_verts[:, 0].astype("<f4")
        vertex_buf["y"] = out_verts[:, 1].astype("<f4")
        vertex_buf["z"] = out_verts[:, 2].astype("<f4")
        vertex_buf["nx"] = out_normals[:, 0].astype("<f4")
        vertex_buf["ny"] = out_normals[:, 1].astype("<f4")
        vertex_buf["nz"] = out_normals[:, 2].astype("<f4")
        vertex_buf["red"] = out_rgb[:, 0]
        vertex_buf["green"] = out_rgb[:, 1]
        vertex_buf["blue"] = out_rgb[:, 2]

    face_dtype = np.dtype(
        [("count", "u1"), ("i0", "<i4"), ("i1", "<i4"), ("i2", "<i4")]
    )
    face_buf = np.empty(len(out_faces), dtype=face_dtype)
    if len(out_faces) > 0:
        face_buf["count"] = 3
        face_buf["i0"] = out_faces[:, 0].astype("<i4")
        face_buf["i1"] = out_faces[:, 1].astype("<i4")
        face_buf["i2"] = out_faces[:, 2].astype("<i4")

    header = (
        "ply\n"
        "format binary_little_endian 1.0\n"
        "comment SmartCompostBin RealSense D401 floor-leveled mesh\n"
        f"element vertex {len(out_verts)}\n"
        "property float x\n"
        "property float y\n"
        "property float z\n"
        "property float nx\n"
        "property float ny\n"
        "property float nz\n"
        "property uchar red\n"
        "property uchar green\n"
        "property uchar blue\n"
        f"element face {len(out_faces)}\n"
        "property list uchar int vertex_indices\n"
        "end_header\n"
    ).encode("ascii")

    out_file = Path(output_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    with open(out_file, "wb") as handle:
        handle.write(header)
        if len(vertex_buf) > 0:
            handle.write(vertex_buf.tobytes())
        if len(face_buf) > 0:
            handle.write(face_buf.tobytes())

    if len(out_verts) > 0:
        bmin = tuple(float(v) for v in np.min(out_verts, axis=0))
        bmed = tuple(float(v) for v in np.median(out_verts, axis=0))
        bmax = tuple(float(v) for v in np.max(out_verts, axis=0))
    else:
        bmin = bmed = bmax = None

    return MeshStats(
        vertex_count=len(out_verts),
        face_count=len(out_faces),
        bbox_min=bmin,
        bbox_median=bmed,
        bbox_max=bmax,
        used_extrinsics=used_extrinsics,
    )


def extrinsics_path(data_dir: str | Path) -> Path:
    """Return the canonical path for persisted D401 extrinsic floor calibration."""
    return Path(data_dir) / CALIBRATION_SUBDIR / EXTRINSICS_FILENAME


def save_extrinsics_atomic(calibration: ExtrinsicsCalibration, path: str | Path) -> Path:
    """Atomically persist extrinsic calibration JSON with fsync + os.replace()."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(calibration.to_dict(), indent=2, sort_keys=True) + "\n"

    fd, tmp_name = tempfile.mkstemp(
        prefix=".realsense_extrinsics.", suffix=".tmp", dir=str(target.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return target


def load_extrinsics(path: str | Path) -> ExtrinsicsCalibration | None:
    """Load and validate persisted extrinsic calibration JSON, or return None."""
    target = Path(path)
    if not target.is_file():
        return None
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            raise ValueError("Extrinsics JSON must be an object")
        return ExtrinsicsCalibration.from_dict(raw)
    except Exception as exc:
        logging.warning("Ignoring invalid RealSense extrinsics at %s: %s", target, exc)
        return None


def encode_extrinsics_backup_tag(calibration: ExtrinsicsCalibration) -> str:
    """Encode extrinsics into a compact JSON string suitable for an OpenBalena device tag."""
    compact = {
        "r": [round(float(v), 6) for v in calibration.R.reshape(9)],
        "t": [round(float(v), 5) for v in calibration.t_m.reshape(3)],
        "d": round(float(calibration.floor_distance_m), 4),
        "a": round(float(calibration.tilt_deg), 2),
        "ts": calibration.calibrated_at_utc,
    }
    return json.dumps(compact, separators=(",", ":"))


def decode_extrinsics_backup_tag(raw: str) -> ExtrinsicsCalibration | None:
    """Decode a compact OpenBalena extrinsics backup tag value, re-orthogonalizing R."""
    try:
        payload = json.loads(raw)
        if not isinstance(payload, Mapping):
            return None
        r_vals = payload["r"]
        t_vals = payload["t"]
        if not isinstance(r_vals, list) or len(r_vals) != 9:
            return None
        if not isinstance(t_vals, list) or len(t_vals) != 3:
            return None
        R_raw = np.asarray(r_vals, dtype=np.float64).reshape(3, 3)
        if not validate_rotation_matrix(R_raw, tol=5e-3):
            return None
        # Project onto nearest SO(3) matrix to absorb 6-decimal rounding drift.
        u, _, vh = np.linalg.svd(R_raw)
        R = u @ vh
        if float(np.linalg.det(R)) < 0.0:
            u[:, -1] *= -1.0
            R = u @ vh
        t_m = np.asarray(t_vals, dtype=np.float64)
        if not np.all(np.isfinite(t_m)):
            return None
        return ExtrinsicsCalibration(
            R=R,
            t_m=t_m,
            floor_distance_m=float(payload.get("d", 0.0)),
            tilt_deg=float(payload.get("a", 0.0)),
            valid_roi_ratio=1.0,
            inlier_ratio=1.0,
            plane_rms_mm=0.0,
            calibrated_at_utc=str(payload.get("ts", "")),
        )
    except Exception:
        return None


def read_extrinsics_from_balena_tag(
    *,
    tag_key: str = "REALSENSE_EXTRINSICS_BACKUP",
    environ: Mapping[str, str] | None = None,
    client_factory: Callable[[], Any] | None = None,
) -> ExtrinsicsCalibration | None:
    """
    Best-effort read of the compact RealSense extrinsics backup tag from openBalena.
    Never raises; returns None when unconfigured, missing, or unreachable.
    """
    from drivers.BalenaTagReporter import (
        API_KEY_VARIABLE,
        API_URL_VARIABLE,
        DEVICE_UUID_VARIABLE,
        REQUIRED_VARIABLES,
        _balena_host_from_api_url,
        _default_client_factory,
    )

    source = os.environ if environ is None else environ
    values = {name: (source.get(name) or "").strip() for name in REQUIRED_VARIABLES}
    if any(not v for v in values.values()):
        return None

    api_host = _balena_host_from_api_url(values[API_URL_VARIABLE])
    if api_host is None:
        return None

    try:
        client = (
            client_factory()
            if client_factory is not None
            else _default_client_factory(api_host, values[API_KEY_VARIABLE])
        )
        tags = client.models.device.tags.get_all_by_device(values[DEVICE_UUID_VARIABLE])
        for tag in tags or ():
            if isinstance(tag, Mapping) and tag.get("tag_key") == tag_key:
                raw_val = tag.get("value")
                if isinstance(raw_val, str) and raw_val.strip():
                    return decode_extrinsics_backup_tag(raw_val)
    except Exception as exc:
        logging.warning(
            "Unable to read Balena device tag %s (%s); continuing without backup",
            tag_key,
            type(exc).__name__,
        )
    return None


def resolve_extrinsics(
    data_dir: str | Path,
    *,
    allow_balena_fallback: bool = True,
    environ: Mapping[str, str] | None = None,
    client_factory: Callable[[], Any] | None = None,
) -> ExtrinsicsCalibration | None:
    """
    Resolve D401 floor-leveling extrinsics:
    1. Local persistent file ``<data_dir>/calibration/realsense_extrinsics.json``.
    2. Optional OpenBalena ``REALSENSE_EXTRINSICS_BACKUP`` device tag (persisted
       locally on recovery).
    """
    local_file = extrinsics_path(data_dir)
    loaded = load_extrinsics(local_file)
    if loaded is not None:
        return loaded

    if not allow_balena_fallback:
        return None

    recovered = read_extrinsics_from_balena_tag(
        environ=environ, client_factory=client_factory
    )
    if recovered is not None:
        try:
            save_extrinsics_atomic(recovered, local_file)
            logging.info(
                "Recovered RealSense extrinsics from Balena backup tag to %s",
                local_file,
            )
        except Exception as exc:
            logging.warning(
                "Recovered RealSense extrinsics from Balena tag but failed to persist locally: %s",
                exc,
            )
    return recovered
