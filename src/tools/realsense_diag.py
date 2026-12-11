#!/usr/bin/env python3
"""
Database-free RealSense D401 bare-floor diagnostic and extrinsic floor-tare CLI.

Intended for authorized openBalena Local Mode bench validation (with main.py
paused so /dev/spidev0.0 and the D401 USB interface are free). Drives the
SK6812 ring full white (0, 0, 0, 255), runs one 6-frame disparity-filtered
capture + RANSAC/SVD floor-plane fit, and prints health metrics plus vertex
bounding boxes without creating any scan records or uploading to /api/scan.

Usage:
    PYTHONPATH=src python3 src/tools/realsense_diag.py
    PYTHONPATH=src python3 src/tools/realsense_diag.py --save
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
from time import monotonic, sleep
from typing import Any, Iterator

import numpy as np

from helpers.realsense_geometry import (
    DEFAULT_MAX_DEPTH_M,
    DEFAULT_MAX_EDGE_M,
    DEFAULT_MIN_DEPTH_M,
    FloorTareResult,
    build_and_write_binary_ply,
    encode_extrinsics_backup_tag,
    extrinsics_path,
    fit_floor_plane_extrinsics,
    save_extrinsics_atomic,
    transform_vertices_camera_to_bin,
)


def compute_vertex_bbox_summary(
    vertices_hw3: np.ndarray,
    *,
    min_depth_m: float = DEFAULT_MIN_DEPTH_M,
    max_depth_m: float = DEFAULT_MAX_DEPTH_M,
    extrinsics=None,
) -> dict[str, Any]:
    """Return [min, median, max] bounding box stats in camera and bin frames."""
    verts = np.asarray(vertices_hw3, dtype=np.float64)
    valid = (
        np.isfinite(verts).all(axis=2)
        & (verts[:, :, 2] >= min_depth_m)
        & (verts[:, :, 2] <= max_depth_m)
    )
    if not np.any(valid):
        return {"valid_vertices": 0, "camera_bbox": None, "bin_bbox": None}

    cam_pts = verts[valid]
    transformed, used_cal = transform_vertices_camera_to_bin(
        verts, extrinsics=extrinsics, valid_mask=valid
    )
    bin_pts = transformed[valid]

    def _stats(pts: np.ndarray) -> dict[str, list[float]]:
        return {
            "min": [round(float(v), 5) for v in np.min(pts, axis=0)],
            "median": [round(float(v), 5) for v in np.median(pts, axis=0)],
            "max": [round(float(v), 5) for v in np.max(pts, axis=0)],
        }

    return {
        "valid_vertices": int(len(cam_pts)),
        "used_extrinsics": used_cal,
        "camera_bbox": _stats(cam_pts),
        "bin_bbox": _stats(bin_pts),
    }


def build_diagnostic_report(
    tare_result: FloorTareResult,
    bbox_summary: dict[str, Any],
    *,
    saved_path: Path | None = None,
    ply_path: Path | None = None,
) -> dict[str, Any]:
    """Assemble a JSON-serializable summary of a bare-floor diagnostic capture."""
    return {
        "passed": tare_result.passed,
        "checks": dict(tare_result.checks),
        "failure_reasons": list(tare_result.failure_reasons),
        "metrics": {
            "valid_roi_ratio": round(float(tare_result.valid_roi_ratio), 4),
            "inlier_ratio": round(float(tare_result.inlier_ratio), 4),
            "plane_rms_mm": (
                round(float(tare_result.plane_rms_mm), 4)
                if np.isfinite(tare_result.plane_rms_mm)
                else None
            ),
            "floor_distance_m": round(float(tare_result.floor_distance_m), 5),
            "tilt_deg": round(float(tare_result.tilt_deg), 3),
        },
        "bbox": bbox_summary,
        "saved_extrinsics_path": str(saved_path) if saved_path is not None else None,
        "exported_ply_path": str(ply_path) if ply_path is not None else None,
    }


def format_human_report(report: dict[str, Any]) -> str:
    """Render a readable terminal report for bench inspection."""
    status = "PASS" if report["passed"] else "FAIL"
    m = report["metrics"]
    checks = report["checks"]
    lines = [
        f"RealSense D401 Bare-Floor Diagnostic: {status}",
        "-" * 52,
        f"  valid_roi_ratio : {m['valid_roi_ratio']:.4f}  [{'PASS' if checks.get('valid_roi_ratio') else 'FAIL'}] (target >= 0.85)",
        f"  inlier_ratio    : {m['inlier_ratio']:.4f}  [{'PASS' if checks.get('inlier_ratio') else 'FAIL'}] (target >= 0.85)",
        f"  plane_rms_mm    : {m['plane_rms_mm']} mm  [{'PASS' if checks.get('plane_rms_mm') else 'FAIL'}] (target <= 2.0 mm)",
        f"  floor_distance_m: {m['floor_distance_m']:.5f} m  [{'PASS' if checks.get('geometry_bounds') else 'FAIL'}] (target 0.25-0.36 m)",
        f"  tilt_deg        : {m['tilt_deg']:.3f} deg  [{'PASS' if checks.get('geometry_bounds') else 'FAIL'}] (target <= 12.0 deg)",
    ]
    if report["failure_reasons"]:
        lines.append("  Failures        : " + "; ".join(report["failure_reasons"]))

    bbox = report.get("bbox") or {}
    lines.append(f"  valid_vertices  : {bbox.get('valid_vertices', 0)}")
    for label, key in (("camera_bbox (m)", "camera_bbox"), ("bin_bbox    (m)", "bin_bbox")):
        box = bbox.get(key)
        if box:
            lines.append(
                f"  {label} : min={box['min']} median={box['median']} max={box['max']}"
            )
    if report.get("saved_extrinsics_path"):
        lines.append(f"  saved_extrinsics: {report['saved_extrinsics_path']}")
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
    parser = argparse.ArgumentParser(
        description="RealSense D401 bare-floor diagnostic & SE(3) extrinsic tare CLI"
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path("/firmware/data"),
        help="Persistent data directory (default: /firmware/data)",
    )
    parser.add_argument(
        "--save",
        action="store_true",
        help="Persist calibration/realsense_extrinsics.json and mirror Balena tag if all health checks pass",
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
        help="Optional local path to export the floor-leveled binary .ply preview",
    )
    parser.add_argument(
        "--warmup-frames",
        type=int,
        default=24,
        help="Warmup frames to flush before 6-frame temporal accumulation (default: 24)",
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
    from drivers.BalenaTagReporter import (
        BalenaTagReporter,
        REALSENSE_EXTRINSICS_BACKUP_TAG_KEY,
    )
    from drivers.sensors.RealsenseCamera import RealsenseCam

    parent_conn, child_conn = Pipe()
    cam = RealsenseCam(
        child_conn,
        data_dir=args.data_dir,
        warmup_frames=args.warmup_frames,
        capture_frames=args.capture_frames,
        allow_balena_extrinsics_fallback=False,
    )
    cam.data = cam.createDataDict()

    try:
        with _camera_leds_white(enabled=not args.no_led):
            last_exc: Exception | None = None
            vertices_hw3 = None
            color_rgb = None
            for attempt in range(1, 3):
                try:
                    cam._ensure_pipeline_objects()
                    profile = cam._start_pipeline()
                    (
                        _filtered_frameset,
                        _filtered_depth_frame,
                        _color_frame,
                        vertices_hw3,
                        color_rgb,
                    ) = cam._capture_filtered_frameset(profile=profile)
                    break
                except Exception as exc:
                    last_exc = exc
                    logging.warning("Diagnostic capture attempt %d/2 failed: %s", attempt, exc)
                finally:
                    cam._stop_pipeline_safely()

                if attempt == 1:
                    cam._hardware_reset_and_wait()
                    cam._discard_pipeline_objects()

            if vertices_hw3 is None or color_rgb is None:
                raise RuntimeError(f"Diagnostic capture failed: {last_exc}")
    finally:
        cam.kill()
        parent_conn.close()
        child_conn.close()

    tare_result = fit_floor_plane_extrinsics(
        vertices_hw3,
        min_depth_m=cam.min_depth_m,
        max_depth_m=cam.max_depth_m,
    )

    saved_path: Path | None = None
    if args.save and tare_result.passed and tare_result.calibration is not None:
        saved_path = save_extrinsics_atomic(
            tare_result.calibration, extrinsics_path(args.data_dir)
        )
        reporter = BalenaTagReporter.from_environment(
            tag_key=REALSENSE_EXTRINSICS_BACKUP_TAG_KEY,
            warn_on_missing=False,
        )
        if reporter is not None:
            encoded = encode_extrinsics_backup_tag(tare_result.calibration)
            try:
                reporter.set_state(encoded)
                deadline = monotonic() + 5.0
                while reporter.acknowledged_state != encoded and monotonic() < deadline:
                    sleep(0.05)
            finally:
                reporter.close(timeout=1.0)

    ply_path: Path | None = None
    if args.export_ply is not None:
        build_and_write_binary_ply(
            vertices_hw3,
            color_rgb,
            args.export_ply,
            min_depth_m=DEFAULT_MIN_DEPTH_M,
            max_depth_m=DEFAULT_MAX_DEPTH_M,
            max_edge_m=DEFAULT_MAX_EDGE_M,
            extrinsics=tare_result.calibration if tare_result.passed else None,
            bin_radius_m=cam.bin_radius_m,
            xy_bounds_m=cam.xy_bounds_m,
        )
        ply_path = args.export_ply

    bbox_summary = compute_vertex_bbox_summary(
        vertices_hw3,
        min_depth_m=cam.min_depth_m,
        max_depth_m=cam.max_depth_m,
        extrinsics=tare_result.calibration if tare_result.passed else None,
    )
    report = build_diagnostic_report(
        tare_result, bbox_summary, saved_path=saved_path, ply_path=ply_path
    )

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(format_human_report(report))

    return 0 if tare_result.passed else 1


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        stream=sys.stderr,
    )
    args = parse_args(argv)
    return run_diagnostic(args)


if __name__ == "__main__":
    raise SystemExit(main())
