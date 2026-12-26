#!/usr/bin/env python3
"""Standalone 3D scan quality healthcheck for Intel RealSense D401/D405.

Intended for authorized bench/SSH validation with main.py stopped so
/dev/spidev0.0 and the RealSense USB interface are free. Drives the SK6812 ring
white, captures one filtered frameset, checks central-ROI depth fill rate and
3D point-cloud completeness, and exits 0 (PASS) or 1 (FAIL) without writing
files or uploading to /api/scan.

Usage:
    PYTHONPATH=src python3 src/tools/realsense_diag.py
    PYTHONPATH=src python3 src/tools/realsense_diag.py --no-led --json
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from time import sleep
from typing import Any

import numpy as np

from helpers.realsense_geometry import (
    CAPTURE_LOW_FILL_WARNING_RATIO,
    DEFAULT_AE_ROI_FRACTION,
    DEFAULT_MAX_DEPTH_M,
    DEFAULT_MIN_DEPTH_M,
    build_point_cloud,
    compute_depth_telemetry,
)


@dataclass(frozen=True)
class ScanHealth:
    """Quality healthcheck summary for one captured RealSense 3D scan."""

    passed: bool
    valid_roi_ratio: float
    median_depth_m: float | None
    valid_pixel_count: int
    roi_pixel_count: int
    point_count: int
    cloud_extents_m: tuple[float, float, float] | None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of this healthcheck."""
        return {
            "passed": self.passed,
            "valid_roi_ratio": round(self.valid_roi_ratio, 4),
            "median_depth_m": (
                round(self.median_depth_m, 4) if self.median_depth_m is not None else None
            ),
            "valid_pixel_count": self.valid_pixel_count,
            "roi_pixel_count": self.roi_pixel_count,
            "point_count": self.point_count,
            "cloud_extents_m": (
                list(self.cloud_extents_m) if self.cloud_extents_m is not None else None
            ),
        }


def evaluate_scan_health(
    vertices_hw3: np.ndarray,
    color_rgb: np.ndarray,
    filtered_depth_raw: np.ndarray,
    depth_scale: float,
    *,
    min_depth_m: float = DEFAULT_MIN_DEPTH_M,
    max_depth_m: float = DEFAULT_MAX_DEPTH_M,
    roi_fraction: float = DEFAULT_AE_ROI_FRACTION,
    bin_radius_m: float | None = None,
    xy_bounds_m: tuple[float, float, float, float] | None = None,
) -> ScanHealth:
    """Evaluate 3D scan quality from one captured RealSense frameset.

    Args:
        vertices_hw3: Camera-frame vertex grid of shape ``(H, W, 3)`` in meters.
        color_rgb: Aligned uint8 RGB array of shape ``(H, W, 3)``.
        filtered_depth_raw: 2D filtered depth image in raw sensor units.
        depth_scale: Multiplicative factor converting ``filtered_depth_raw`` to meters.
        min_depth_m: Minimum valid depth in meters.
        max_depth_m: Maximum valid depth in meters.
        roi_fraction: Central ROI width/height fraction for fill-rate telemetry.
        bin_radius_m: Optional cylindrical XY wall-mask radius in meters.
        xy_bounds_m: Optional rectangular ``(min_x, max_x, min_y, max_y)`` mask.

    Returns:
        ``ScanHealth`` summarizing ROI depth fill rate, median range, and 3D
        point-cloud completeness. Passes when ``valid_roi_ratio >= 0.50`` and
        ``point_count > 0``.
    """
    telemetry = compute_depth_telemetry(
        filtered_depth_raw,
        depth_scale=depth_scale,
        min_depth_m=min_depth_m,
        max_depth_m=max_depth_m,
        roi_fraction=roi_fraction,
    )
    cloud = build_point_cloud(
        vertices_hw3,
        color_rgb,
        min_depth_m=min_depth_m,
        max_depth_m=max_depth_m,
        bin_radius_m=bin_radius_m,
        xy_bounds_m=xy_bounds_m,
    )

    point_count = len(cloud.vertices)
    raw_extents = cloud.extents if point_count > 0 else None
    extents = (
        (
            round(float(raw_extents[0]), 4),
            round(float(raw_extents[1]), 4),
            round(float(raw_extents[2]), 4),
        )
        if raw_extents is not None
        else None
    )

    passed = (
        telemetry.valid_roi_ratio >= CAPTURE_LOW_FILL_WARNING_RATIO and point_count > 0
    )
    return ScanHealth(
        passed=passed,
        valid_roi_ratio=telemetry.valid_roi_ratio,
        median_depth_m=telemetry.median_depth_m,
        valid_pixel_count=telemetry.valid_pixel_count,
        roi_pixel_count=telemetry.roi_pixel_count,
        point_count=point_count,
        cloud_extents_m=extents,
    )


def format_health_report(health: ScanHealth) -> str:
    """Render a compact terminal healthcheck summary for bench inspection.

    Args:
        health: Result returned by ``evaluate_scan_health``.

    Returns:
        Human-readable multi-line healthcheck report.
    """
    status = "PASS" if health.passed else "FAIL"
    fill_ok = health.valid_roi_ratio >= CAPTURE_LOW_FILL_WARNING_RATIO
    cloud_ok = health.point_count > 0
    median_str = f"{health.median_depth_m:.3f} m" if health.median_depth_m is not None else "n/a"
    extents_str = (
        f"X={health.cloud_extents_m[0]:.3f} m, Y={health.cloud_extents_m[1]:.3f} m, Z={health.cloud_extents_m[2]:.3f} m"
        if health.cloud_extents_m is not None
        else "n/a"
    )
    return "\n".join(
        [
            f"RealSense 3D Scan Healthcheck: {status}",
            f"  roi_fill_rate   : {health.valid_roi_ratio * 100:.1f}% "
            f"({health.valid_pixel_count}/{health.roi_pixel_count}, "
            f"target >= {CAPTURE_LOW_FILL_WARNING_RATIO * 100:.0f}%) "
            f"[{'PASS' if fill_ok else 'FAIL'}]",
            f"  median_depth_m  : {median_str}",
            f"  point_cloud     : {health.point_count} points "
            f"[{'PASS' if cloud_ok else 'FAIL'}]",
            f"  cloud_extents_m : {extents_str}",
        ]
    )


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
    """Parse CLI arguments for the RealSense 3D scan healthcheck."""
    parser = argparse.ArgumentParser(
        description="RealSense D401/D405 3D scan quality healthcheck"
    )
    parser.add_argument(
        "--no-led",
        action="store_true",
        help="Do not drive /dev/spidev0.0 LEDDriver white during capture",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output machine-readable JSON instead of human-readable text",
    )
    return parser.parse_args(argv)


def run_healthcheck(args: argparse.Namespace) -> int:
    """Capture one filtered RealSense frameset and print 3D scan health."""
    from drivers.sensors.RealsenseCamera import RealsenseCam, RealSenseConfig

    config = RealSenseConfig.from_env()
    cam = RealsenseCam(config=config)

    try:
        with _camera_leds_white(enabled=not args.no_led):
            captured = cam.capture_frame(max_attempts=2)
    finally:
        cam.kill()

    health = evaluate_scan_health(
        captured.vertices_hw3,
        captured.color_rgb,
        captured.filtered_depth_raw,
        captured.depth_scale,
        min_depth_m=config.min_depth_m,
        max_depth_m=config.max_depth_m,
        roi_fraction=config.ae_roi_fraction,
        bin_radius_m=config.bin_radius_m,
        xy_bounds_m=config.xy_bounds_m,
    )

    if args.json:
        print(json.dumps(health.to_dict(), indent=2))
    else:
        print(format_health_report(health))

    return 0 if health.passed else 1


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        stream=sys.stderr,
    )
    return run_healthcheck(parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
