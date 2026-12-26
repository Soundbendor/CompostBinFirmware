#!/usr/bin/env python3
"""Database-free RealSense D401/D405 depth-quality diagnostic and PLY preview CLI.

Intended for authorized openBalena Local Mode bench validation (with main.py
paused so /dev/spidev0.0 and the RealSense USB interface are free). Drives the
SK6812 ring full white (0, 0, 0, 255), runs one 6-frame disparity-filtered
capture, and prints central-ROI depth telemetry and vertex bounding boxes without
creating any scan records or uploading to /api/scan.

Usage:
    PYTHONPATH=src python3 src/tools/realsense_diag.py
    PYTHONPATH=src python3 src/tools/realsense_diag.py --export-ply /tmp/preview.ply
    PYTHONPATH=src python3 src/tools/realsense_diag.py --json --no-led
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import logging
from multiprocessing import Pipe
from pathlib import Path
import sys
from time import sleep
from typing import Any, Iterator

import numpy as np

from helpers.realsense_geometry import (
    CAPTURE_LOW_FILL_WARNING_RATIO,
    DEFAULT_MAX_DEPTH_M,
    DEFAULT_MAX_EDGE_M,
    DEFAULT_MIN_DEPTH_M,
    DepthTelemetry,
    build_and_write_binary_ply,
    center_vertices_for_display,
    compute_depth_telemetry,
)


def compute_vertex_bbox_summary(
    vertices_hw3: np.ndarray,
    *,
    min_depth_m: float = DEFAULT_MIN_DEPTH_M,
    max_depth_m: float = DEFAULT_MAX_DEPTH_M,
) -> dict[str, Any]:
    """Return ``[min, median, max]`` bounding box stats in camera and centered frames.

    Args:
        vertices_hw3: Camera-frame vertex grid of shape ``(H, W, 3)`` in meters.
        min_depth_m: Lower bound of valid depth window in meters.
        max_depth_m: Upper bound of valid depth window in meters.

    Returns:
        Dictionary containing valid vertex count and camera/centered bounding boxes.
    """
    verts = np.asarray(vertices_hw3, dtype=np.float64)
    valid = (
        np.isfinite(verts).all(axis=2)
        & (verts[:, :, 2] >= min_depth_m)
        & (verts[:, :, 2] <= max_depth_m)
    )
    if not np.any(valid):
        return {"valid_vertices": 0, "camera_bbox": None, "centered_bbox": None}

    cam_pts = verts[valid]
    centered = center_vertices_for_display(verts, valid_mask=valid)
    centered_pts = centered[valid]

    def _stats(pts: np.ndarray) -> dict[str, list[float]]:
        return {
            "min": [round(float(v), 5) for v in np.min(pts, axis=0)],
            "median": [round(float(v), 5) for v in np.median(pts, axis=0)],
            "max": [round(float(v), 5) for v in np.max(pts, axis=0)],
        }

    return {
        "valid_vertices": int(len(cam_pts)),
        "camera_bbox": _stats(cam_pts),
        "centered_bbox": _stats(centered_pts),
    }


def build_diagnostic_report(
    telemetry: DepthTelemetry,
    bbox_summary: dict[str, Any],
    *,
    ply_path: Path | None = None,
) -> dict[str, Any]:
    """Assemble a JSON-serializable summary of a depth-quality diagnostic capture.

    Args:
        telemetry: Central-ROI fill-rate and median depth summary.
        bbox_summary: Output of ``compute_vertex_bbox_summary``.
        ply_path: Optional exported binary PLY preview path.

    Returns:
        JSON-serializable report dictionary.
    """
    passed = telemetry.valid_roi_ratio >= CAPTURE_LOW_FILL_WARNING_RATIO
    return {
        "passed": passed,
        "metrics": {
            "valid_roi_ratio": round(float(telemetry.valid_roi_ratio), 4),
            "median_depth_m": (
                round(float(telemetry.median_depth_m), 5)
                if telemetry.median_depth_m is not None
                else None
            ),
            "valid_pixel_count": int(telemetry.valid_pixel_count),
            "roi_pixel_count": int(telemetry.roi_pixel_count),
        },
        "bbox": bbox_summary,
        "exported_ply_path": str(ply_path) if ply_path is not None else None,
    }


def format_human_report(report: dict[str, Any]) -> str:
    """Render a readable terminal report for bench inspection.

    Args:
        report: Dictionary returned by ``build_diagnostic_report``.

    Returns:
        Formatted multi-line string.
    """
    status = "PASS" if report["passed"] else "FAIL"
    m = report["metrics"]
    median_str = (
        f"{m['median_depth_m']:.5f} m" if m["median_depth_m"] is not None else "n/a"
    )
    lines = [
        f"RealSense Depth Diagnostic: {status}",
        "-" * 52,
        f"  valid_roi_ratio : {m['valid_roi_ratio']:.4f}  (target >= {CAPTURE_LOW_FILL_WARNING_RATIO:.2f})",
        f"  median_depth_m  : {median_str}",
        f"  valid_pixels    : {m['valid_pixel_count']}/{m['roi_pixel_count']}",
    ]

    bbox = report.get("bbox") or {}
    lines.append(f"  valid_vertices  : {bbox.get('valid_vertices', 0)}")
    for label, key in (
        ("camera_bbox   (m)", "camera_bbox"),
        ("centered_bbox (m)", "centered_bbox"),
    ):
        box = bbox.get(key)
        if box:
            lines.append(
                f"  {label} : min={box['min']} median={box['median']} max={box['max']}"
            )
    if report.get("exported_ply_path"):
        lines.append(f"  exported_ply    : {report['exported_ply_path']}")
    return "\n".join(lines)


@contextmanager
def _camera_leds_white(enabled: bool) -> Iterator[None]:
    """Drive the SK6812 ring full DC white (0, 0, 0, 255) for capture, then turn off."""
    if not enabled:
        yield
        return

    from drivers.sensors.LEDDriver import LEDDriver

    led = LEDDriver(isBootFromUpdate=True)
    led.data = led.createDataDict()
    led.initialize()
    try:
        led.cameraMode()
        led.pixels.show()
        sleep(0.2)
        yield
    finally:
        try:
            led.kill()
        except Exception as exc:
            logging.warning("Failed to turn off LEDs cleanly: %s", exc)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for the RealSense diagnostic utility."""
    parser = argparse.ArgumentParser(
        description="RealSense D401/D405 depth-quality diagnostic & PLY preview CLI"
    )
    parser.add_argument(
        "--no-led",
        action="store_true",
        help="Do not drive /dev/spidev0.0 LEDDriver white during capture",
    )
    parser.add_argument(
        "--export-ply",
        type=Path,
        default=None,
        help="Optional local path to export the median-centered binary .ply preview",
    )
    parser.add_argument(
        "--warmup-frames",
        type=int,
        default=24,
        help="Warmup frames to flush before temporal accumulation (default: 24)",
    )
    parser.add_argument(
        "--capture-frames",
        type=int,
        default=6,
        help="Consecutive framesets to push through the disparity filter chain (default: 6)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output machine-readable JSON instead of human-readable text",
    )
    return parser.parse_args(argv)


def run_diagnostic(args: argparse.Namespace) -> int:
    """Capture one filtered RealSense frameset and print depth/mesh diagnostics."""
    from drivers.sensors.RealsenseCamera import RealsenseCam

    parent_conn, child_conn = Pipe()
    cam = RealsenseCam(
        child_conn,
        warmup_frames=args.warmup_frames,
        capture_frames=args.capture_frames,
    )
    cam.data = cam.createDataDict()

    try:
        with _camera_leds_white(enabled=not args.no_led):
            last_exc: Exception | None = None
            filtered_depth_m = None
            vertices_hw3 = None
            color_rgb = None
            for attempt in range(1, 3):
                try:
                    cam._ensure_pipeline_objects()
                    profile = cam._start_pipeline()
                    (
                        _filtered_frameset,
                        filtered_depth_frame,
                        _color_frame,
                        vertices_hw3,
                        color_rgb,
                    ) = cam._capture_filtered_frameset(profile=profile)
                    filtered_depth_m = (
                        np.asanyarray(filtered_depth_frame.get_data(), dtype=np.float64)
                        * float(cam.depth_scale)
                    )
                    break
                except Exception as exc:
                    last_exc = exc
                    logging.warning("Diagnostic capture attempt %d/2 failed: %s", attempt, exc)
                finally:
                    cam._stop_pipeline_safely()

                if attempt == 1:
                    cam._hardware_reset_and_wait()
                    cam._discard_pipeline_objects()

            if filtered_depth_m is None or vertices_hw3 is None or color_rgb is None:
                raise RuntimeError(f"Diagnostic capture failed: {last_exc}")
    finally:
        cam.kill()
        parent_conn.close()
        child_conn.close()

    telemetry = compute_depth_telemetry(
        filtered_depth_m,
        min_depth_m=cam.min_depth_m,
        max_depth_m=cam.max_depth_m,
        roi_fraction=cam.ae_roi_fraction,
    )

    ply_path: Path | None = None
    if args.export_ply is not None:
        build_and_write_binary_ply(
            vertices_hw3,
            color_rgb,
            args.export_ply,
            min_depth_m=DEFAULT_MIN_DEPTH_M,
            max_depth_m=DEFAULT_MAX_DEPTH_M,
            max_edge_m=DEFAULT_MAX_EDGE_M,
            bin_radius_m=cam.bin_radius_m,
            xy_bounds_m=cam.xy_bounds_m,
        )
        ply_path = args.export_ply

    bbox_summary = compute_vertex_bbox_summary(
        vertices_hw3,
        min_depth_m=cam.min_depth_m,
        max_depth_m=cam.max_depth_m,
    )
    report = build_diagnostic_report(telemetry, bbox_summary, ply_path=ply_path)

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(format_human_report(report))

    return 0 if report["passed"] else 1


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        stream=sys.stderr,
    )
    args = parse_args(argv)
    return run_diagnostic(args)


if __name__ == "__main__":
    raise SystemExit(main())
