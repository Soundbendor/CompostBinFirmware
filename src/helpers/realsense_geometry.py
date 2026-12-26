"""NumPy + trimesh geometry, binary PLY mesh construction, depth visualization, and
ROI telemetry helpers for Intel RealSense D401/D405.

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
DEFAULT_MAX_EDGE_M = 0.018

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


@dataclass(frozen=True)
class MeshStats:
    """Summary geometry statistics of an exported binary PLY mesh."""

    vertex_count: int
    face_count: int
    bbox_min: tuple[float, float, float] | None
    bbox_median: tuple[float, float, float] | None
    bbox_max: tuple[float, float, float] | None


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
    depth_m_hw: np.ndarray,
    *,
    min_depth_m: float = DEFAULT_MIN_DEPTH_M,
    max_depth_m: float = DEFAULT_MAX_DEPTH_M,
    roi_fraction: float = DEFAULT_AE_ROI_FRACTION,
) -> DepthTelemetry:
    """Compute central-ROI valid depth fill ratio and median depth in meters.

    Args:
        depth_m_hw: 2D depth image in meters of shape ``(H, W)``.
        min_depth_m: Lower bound of valid depth window in meters.
        max_depth_m: Upper bound of valid depth window in meters.
        roi_fraction: Central ROI width/height fraction.

    Returns:
        Populated ``DepthTelemetry`` summary for the central ROI.
    """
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


def center_vertices_for_display(
    vertices_hw3: np.ndarray,
    *,
    valid_mask: np.ndarray | None = None,
) -> np.ndarray:
    """Flip camera axes to +Z-up and center valid vertices on their median.

    Args:
        vertices_hw3: Camera-frame vertex grid of shape ``(H, W, 3)`` in meters.
        valid_mask: Optional boolean ``(H, W)`` mask identifying valid vertices for
            median centering. Defaults to finite vertices with positive camera Z.

    Returns:
        Centered, right-side-up vertex grid of shape ``(H, W, 3)`` in meters.
    """
    verts = np.asarray(vertices_hw3, dtype=np.float64)
    flip_matrix = np.diag([1.0, -1.0, -1.0, 1.0])
    transformed = trimesh.transform_points(
        verts.reshape(-1, 3), flip_matrix
    ).reshape(verts.shape)

    mask = valid_mask
    if mask is None:
        mask = np.isfinite(transformed).all(axis=2) & (verts[:, :, 2] > 0.0)
    if np.any(mask):
        median = np.median(transformed[mask], axis=0)
        transformed = transformed - median
    return transformed


def apply_xy_wall_mask(
    transformed_hw3: np.ndarray,
    valid_mask: np.ndarray,
    *,
    bin_radius_m: float | None = None,
    xy_bounds_m: tuple[float, float, float, float] | None = None,
) -> np.ndarray:
    """Drop vertices outside an optional cylindrical radius or rectangular XY box.

    Args:
        transformed_hw3: Centered vertex grid of shape ``(H, W, 3)`` in meters.
        valid_mask: Existing boolean ``(H, W)`` validity mask.
        bin_radius_m: Optional maximum radial distance from ``(0, 0)`` in meters.
        xy_bounds_m: Optional ``(min_x, max_x, min_y, max_y)`` bounds in meters.

    Returns:
        Updated boolean ``(H, W)`` mask with out-of-bounds pixels cleared.
    """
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


def build_and_write_binary_ply(
    vertices_hw3: np.ndarray,
    rgb_hw3: np.ndarray,
    output_path: str | Path,
    *,
    min_depth_m: float = DEFAULT_MIN_DEPTH_M,
    max_depth_m: float = DEFAULT_MAX_DEPTH_M,
    max_edge_m: float = DEFAULT_MAX_EDGE_M,
    bin_radius_m: float | None = None,
    xy_bounds_m: tuple[float, float, float, float] | None = None,
) -> MeshStats:
    """Build a depth-filtered, median-centered triangle mesh and export a binary PLY.

    Args:
        vertices_hw3: Camera-frame vertex grid of shape ``(H, W, 3)`` in meters.
        rgb_hw3: Aligned uint8 RGB array of shape ``(H, W, 3)``.
        output_path: Destination path for the binary little-endian PLY file.
        min_depth_m: Minimum valid camera-frame Z depth in meters.
        max_depth_m: Maximum valid camera-frame Z depth in meters.
        max_edge_m: Maximum allowed triangle edge length in meters.
        bin_radius_m: Optional cylindrical XY wall-mask radius in meters.
        xy_bounds_m: Optional rectangular ``(min_x, max_x, min_y, max_y)`` mask.

    Returns:
        Summary geometry statistics for the exported mesh.

    Raises:
        ValueError: If input vertex or RGB array shapes are invalid or mismatched.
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

    transformed = center_vertices_for_display(verts, valid_mask=valid)

    # Apply optional cylindrical / rectangular XY wall masking and re-center on
    # the remaining interior vertices so (0, 0, 0) stays at the pile median.
    if bin_radius_m is not None or xy_bounds_m is not None:
        valid = apply_xy_wall_mask(
            transformed,
            valid,
            bin_radius_m=bin_radius_m,
            xy_bounds_m=xy_bounds_m,
        )
        if np.any(valid):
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
    raw_faces = (
        np.concatenate((tri1, tri2), axis=0)
        if (len(tri1) or len(tri2))
        else np.empty((0, 3), dtype=np.int32)
    )

    flat_verts = transformed.reshape(-1, 3)
    flat_rgb = rgb.reshape(-1, 3)

    if len(raw_faces) > 0:
        # Keep only vertices referenced by at least one valid triangle so isolated
        # glare speckles cannot float detached outside the surface and skew AABB.
        mesh = trimesh.Trimesh(
            vertices=flat_verts,
            faces=raw_faces,
            vertex_colors=flat_rgb,
            process=False,
        )
        mesh.remove_unreferenced_vertices()
    else:
        flat_valid = valid.reshape(-1)
        mesh = trimesh.Trimesh(
            vertices=flat_verts[flat_valid],
            faces=np.empty((0, 3), dtype=np.int32),
            vertex_colors=flat_rgb[flat_valid],
            process=False,
        )

    out_verts = np.asarray(mesh.vertices, dtype=np.float64)
    out_faces = np.asarray(mesh.faces, dtype=np.int32)
    has_vertices = len(out_verts) > 0

    ply_bytes = trimesh.exchange.ply.export_ply(
        mesh,
        encoding="binary",
        vertex_normal=len(out_faces) > 0,
    )

    out_file = Path(output_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_bytes(ply_bytes)

    if has_vertices:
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
    )
