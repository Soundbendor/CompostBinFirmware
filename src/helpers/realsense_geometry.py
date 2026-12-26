"""NumPy + trimesh point-cloud export, depth visualization, and ROI telemetry helpers
for Intel RealSense D401/D405.

This module intentionally avoids importing pyrealsense2 so workstation unit tests
and offline tools can run deterministically without camera hardware.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import math
from pathlib import Path

import numpy as np
import trimesh

# Physical depth window for the enclosed Smart Compost Bin (empty floor ~0.21-0.31 m,
# 4-inch pile ~0.11-0.20 m, D401/D405 848x480 Min-Z = 0.070 m).
DEFAULT_MIN_DEPTH_M = 0.07
DEFAULT_MAX_DEPTH_M = 0.45
DEFAULT_DEPTH_VIZ_MIN_M = 0.08
DEFAULT_DEPTH_VIZ_MAX_M = 0.38

DEFAULT_AE_ROI_FRACTION = 0.55

# Runtime capture health warning threshold.
CAPTURE_LOW_FILL_WARNING_RATIO = 0.50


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
class DepthTelemetry:
    """Per-capture depth fill-rate and median range metrics on the central ROI."""

    valid_roi_ratio: float
    median_depth_m: float | None
    valid_pixel_count: int
    roi_pixel_count: int


def compute_roi_bounds(
    width: int, height: int, fraction: float
) -> tuple[int, int, int, int]:
    """Compute centered integer ROI bounds covering a fraction of image dimensions.

    Args:
        width: Image width in pixels.
        height: Image height in pixels.
        fraction: Fraction of width and height to cover, clamped to ``[0.05, 1.0]``.

    Returns:
        Tuple ``(min_x, max_x, min_y, max_y)`` with exclusive max bounds for slicing.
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
    depth_hw: np.ndarray,
    *,
    depth_scale: float = 1.0,
    min_depth_m: float = DEFAULT_MIN_DEPTH_M,
    max_depth_m: float = DEFAULT_MAX_DEPTH_M,
    roi_fraction: float = DEFAULT_AE_ROI_FRACTION,
) -> DepthTelemetry:
    """Compute central-ROI valid depth fill ratio and median depth in meters.

    Args:
        depth_hw: 2D depth image of shape ``(H, W)`` in meters (when
            ``depth_scale=1.0``) or raw sensor units scaled by ``depth_scale``.
        depth_scale: Multiplicative factor converting ``depth_hw`` units to
            meters. Defaults to ``1.0`` (input already in meters).
        min_depth_m: Lower bound of valid depth window in meters.
        max_depth_m: Upper bound of valid depth window in meters.
        roi_fraction: Central ROI width/height fraction.

    Returns:
        Populated ``DepthTelemetry`` summary for the central ROI.

    Raises:
        ValueError: If ``depth_scale`` is not positive and finite.
    """
    scale = float(depth_scale)
    if not math.isfinite(scale) or scale <= 0.0:
        raise ValueError(f"depth_scale must be positive and finite, got {depth_scale!r}")

    raw = np.asarray(depth_hw)
    if raw.ndim != 2 or raw.size == 0:
        return DepthTelemetry(0.0, None, 0, 0)

    h, w = raw.shape
    min_x, max_x, min_y, max_y = compute_roi_bounds(w, h, roi_fraction)
    roi_raw = raw[min_y:max_y, min_x:max_x]
    roi_total = int(roi_raw.size)
    if roi_total == 0:
        return DepthTelemetry(0.0, None, 0, 0)

    roi = (
        roi_raw.astype(np.float64, copy=False)
        if scale == 1.0
        else roi_raw.astype(np.float64) * scale
    )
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
    """Map metric depth values linearly across the Jet LUT with invalid pixels black.

    Args:
        depth_image: Raw 2D depth sensor array (e.g. ``uint16`` Z16).
        depth_scale: Conversion factor from raw depth units to meters.
        min_depth_m: Near bound of visualization range in meters.
        max_depth_m: Far bound of visualization range in meters.

    Returns:
        ``uint8`` RGB image of shape ``(H, W, 3)`` where valid depths map to Jet
        LUT indices ``[1..255]`` and invalid/out-of-window pixels are ``(0, 0, 0)``.

    Raises:
        ValueError: If ``depth_image`` is not 2D, ``depth_scale`` is invalid, or
            ``max_depth_m <= min_depth_m``.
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
    valid = (
        (raw > 0)
        & np.isfinite(depth_m)
        & (depth_m >= min_depth_m)
        & (depth_m <= max_depth_m)
    )

    rgb = np.zeros((raw.shape[0], raw.shape[1], 3), dtype=np.uint8)
    if not np.any(valid):
        return rgb

    span = float(max_depth_m - min_depth_m)
    norm = (depth_m[valid] - np.float32(min_depth_m)) / np.float32(span)
    indices = np.clip(np.rint(norm * 254.0) + 1.0, 1, 255).astype(np.uint8)
    rgb[valid] = JET_LUT_RGB[indices]
    return rgb


def parse_xy_bounds_env(raw: str | None) -> tuple[float, float, float, float] | None:
    """Parse ``min_x,max_x,min_y,max_y`` (meters) from an environment variable string.

    Args:
        raw: Environment variable string or None.

    Returns:
        Validated ``(min_x, max_x, min_y, max_y)`` tuple, or None when unset/invalid.
    """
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


def _xy_wall_keep_mask(
    points_n3: np.ndarray,
    *,
    bin_radius_m: float | None = None,
    xy_bounds_m: tuple[float, float, float, float] | None = None,
) -> np.ndarray:
    """Return boolean keep mask for an optional cylindrical radius or XY box."""
    keep = np.ones(len(points_n3), dtype=bool)
    if bin_radius_m is not None and math.isfinite(bin_radius_m) and bin_radius_m > 0.0:
        r2 = points_n3[:, 0] ** 2 + points_n3[:, 1] ** 2
        keep &= r2 <= np.float32(bin_radius_m) ** 2
    if xy_bounds_m is not None:
        min_x, max_x, min_y, max_y = xy_bounds_m
        x, y = points_n3[:, 0], points_n3[:, 1]
        keep &= (x >= min_x) & (x <= max_x) & (y >= min_y) & (y <= max_y)
    return keep


def build_point_cloud(
    vertices_hw3: np.ndarray,
    rgb_hw3: np.ndarray,
    *,
    min_depth_m: float = DEFAULT_MIN_DEPTH_M,
    max_depth_m: float = DEFAULT_MAX_DEPTH_M,
    bin_radius_m: float | None = None,
    xy_bounds_m: tuple[float, float, float, float] | None = None,
) -> trimesh.PointCloud:
    """Build a depth-filtered, median-centered colored point cloud in memory.

    Args:
        vertices_hw3: Camera-frame vertex grid of shape ``(H, W, 3)`` in meters.
        rgb_hw3: Aligned uint8 RGB array of shape ``(H, W, 3)``.
        min_depth_m: Minimum valid camera-frame Z depth in meters.
        max_depth_m: Maximum valid camera-frame Z depth in meters.
        bin_radius_m: Optional cylindrical XY wall-mask radius in meters.
        xy_bounds_m: Optional rectangular ``(min_x, max_x, min_y, max_y)`` mask.

    Returns:
        Centered ``trimesh.PointCloud`` with ``+Z`` pointing up and RGB colors.

    Raises:
        ValueError: If input vertex or RGB array shapes are invalid or mismatched.
    """
    verts = np.asarray(vertices_hw3, dtype=np.float32)
    rgb = np.asarray(rgb_hw3, dtype=np.uint8)
    if verts.ndim != 3 or verts.shape[2] != 3:
        raise ValueError(f"Expected vertices shape (H, W, 3), got {verts.shape}")
    if rgb.shape != verts.shape:
        raise ValueError(f"RGB shape {rgb.shape} does not match vertices shape {verts.shape}")

    valid = (
        np.isfinite(verts).all(axis=2)
        & (verts[:, :, 2] >= min_depth_m)
        & (verts[:, :, 2] <= max_depth_m)
    )
    if not np.any(valid):
        return trimesh.PointCloud(
            vertices=np.empty((0, 3), dtype=np.float32),
            colors=np.empty((0, 3), dtype=np.uint8),
        )

    # Flip camera axes (x, y, z) -> (x, -y, -z) so +Z points up, then median-center.
    pts = verts[valid] * np.array((1.0, -1.0, -1.0), dtype=np.float32)
    colors = rgb[valid]
    pts -= np.median(pts, axis=0).astype(np.float32, copy=False)

    if bin_radius_m is not None or xy_bounds_m is not None:
        keep = _xy_wall_keep_mask(pts, bin_radius_m=bin_radius_m, xy_bounds_m=xy_bounds_m)
        pts = pts[keep]
        colors = colors[keep]
        if len(pts) > 0:
            pts -= np.median(pts, axis=0).astype(np.float32, copy=False)

    return trimesh.PointCloud(vertices=pts, colors=colors)


def build_and_write_binary_ply(
    vertices_hw3: np.ndarray,
    rgb_hw3: np.ndarray,
    output_path: str | Path,
    *,
    min_depth_m: float = DEFAULT_MIN_DEPTH_M,
    max_depth_m: float = DEFAULT_MAX_DEPTH_M,
    bin_radius_m: float | None = None,
    xy_bounds_m: tuple[float, float, float, float] | None = None,
) -> int:
    """Build a depth-filtered, median-centered point cloud and export a binary PLY.

    Args:
        vertices_hw3: Camera-frame vertex grid of shape ``(H, W, 3)`` in meters.
        rgb_hw3: Aligned uint8 RGB array of shape ``(H, W, 3)``.
        output_path: Destination path for the binary little-endian PLY file.
        min_depth_m: Minimum valid camera-frame Z depth in meters.
        max_depth_m: Maximum valid camera-frame Z depth in meters.
        bin_radius_m: Optional cylindrical XY wall-mask radius in meters.
        xy_bounds_m: Optional rectangular ``(min_x, max_x, min_y, max_y)`` mask.

    Returns:
        Number of vertices written to the exported PLY point cloud.

    Raises:
        ValueError: If input vertex or RGB array shapes are invalid or mismatched.
    """
    cloud = build_point_cloud(
        vertices_hw3,
        rgb_hw3,
        min_depth_m=min_depth_m,
        max_depth_m=max_depth_m,
        bin_radius_m=bin_radius_m,
        xy_bounds_m=xy_bounds_m,
    )
    ply_bytes = trimesh.exchange.ply.export_ply(cloud, encoding="binary")

    out_file = Path(output_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_bytes(ply_bytes)

    return len(cloud.vertices)
