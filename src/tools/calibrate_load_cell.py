#!/usr/bin/env python3
"""
Guided bench calibration and empty-bin tare CLI for the NAU7802 load cell.

Follows the 50-bin OIML C2 calibration SOP in ``docs/plans/load_cell_migration.md``:
1. Initializes the NAU7802 (3.0 V LDO, configurable PGA gain, 10 SPS mains rejection,
   internal AFE offset calibration, and 5-sample flush).
2. Measures a settled empty-bin ``zero_offset`` across N samples.
3. Measures a settled span reading with a certified 2-5 kg reference mass and
   sanity-checks sign, saturation, and optional theoretical mV/V bounds.
4. Verifies return-to-zero (and optional check mass) before persisting atomically
   to ``<data_dir>/calibration/nau7802.json``.
5. Prints ready-to-apply OpenBalena per-device backup environment variables and
   optionally appends a sanitized row to a bench QC CSV.
"""

from __future__ import annotations

import argparse
import csv
import math
import os
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TextIO

from drivers.sensors.nau7802_chip import (
    DEVICE_ADDRESS,
    EXPECTED_REVISION_CODE,
    NAU7802Chip,
    NAU7802Error,
)
from helpers.i2c_lock import DEFAULT_I2C_LOCK_PATH, I2CBusLock
from helpers.nau7802_calibration import (
    DEFAULT_GAIN,
    DEFAULT_LDO_VOLTS,
    DEFAULT_SAMPLE_RATE_SPS,
    ENV_CALIBRATION_FACTOR,
    ENV_GAIN,
    ENV_LDO_VOLTS,
    ENV_SAMPLE_RATE_SPS,
    ENV_ZERO_OFFSET,
    NAU7802Calibration,
    load_calibration_file,
    sample_settled_window,
    save_calibration,
    update_zero_offset,
    utc_now_iso,
)

MIN_RECOMMENDED_MASS_G = 500.0
DEFAULT_MASS_G = 2000.0
DEFAULT_SAMPLE_COUNT = 30
DEFAULT_MAX_RETURN_TO_ZERO_G = 3.0
DEFAULT_SETTLE_STDDEV_G = 1.0
DEFAULT_SETTLE_TIMEOUT_S = 8.0
DEFAULT_THEORETICAL_TOLERANCE = 0.25


@dataclass(frozen=True)
class BenchCalibrationResult:
    calibration: NAU7802Calibration
    saved_path: str
    zero_stddev_counts: float
    loaded_stddev_counts: float
    return_to_zero_error_g: float | None
    verify_error_g: float | None
    chip_revision: int


def expected_counts_per_gram(*, capacity_g: float, mv_per_v: float, gain: int) -> float:
    """Theoretical NAU7802 ratiometric slope: 2^24 * gain * (mV/V * 1e-3) / capacity_g."""
    if capacity_g <= 0 or mv_per_v <= 0 or gain <= 0:
        raise ValueError("capacity_g, mv_per_v, and gain must be positive")
    return (float(1 << 24) * float(gain) * (float(mv_per_v) * 1e-3)) / float(capacity_g)


def format_balena_backup_env(calibration: NAU7802Calibration) -> str:
    lines = [
        f"{ENV_CALIBRATION_FACTOR}={calibration.calibration_factor:.6f}",
        f"{ENV_ZERO_OFFSET}={calibration.zero_offset:.2f}",
        f"{ENV_GAIN}={calibration.gain}",
        f"{ENV_LDO_VOLTS}={calibration.ldo_volts:.1f}",
        f"{ENV_SAMPLE_RATE_SPS}={calibration.sample_rate_sps}",
    ]
    return "\n".join(lines)


def _append_qc_csv(
    csv_path: str,
    *,
    bin_label: str,
    result: BenchCalibrationResult,
) -> None:
    parent = os.path.dirname(csv_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    file_exists = os.path.isfile(csv_path) and os.path.getsize(csv_path) > 0
    cal = result.calibration
    zero_noise_g = abs(result.zero_stddev_counts / cal.calibration_factor)
    loaded_noise_g = abs(result.loaded_stddev_counts / cal.calibration_factor)
    with open(csv_path, "a", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        if not file_exists:
            writer.writerow(
                [
                    "timestamp_utc",
                    "bin_label",
                    "gain",
                    "ldo_volts",
                    "sample_rate_sps",
                    "calibration_mass_g",
                    "zero_offset",
                    "calibration_factor",
                    "zero_noise_g",
                    "loaded_noise_g",
                    "return_to_zero_error_g",
                    "verify_error_g",
                ]
            )
        writer.writerow(
            [
                cal.calibrated_at_utc or cal.tared_at_utc or utc_now_iso(),
                bin_label,
                cal.gain,
                f"{cal.ldo_volts:.1f}",
                cal.sample_rate_sps,
                "" if cal.calibration_mass_g is None else f"{cal.calibration_mass_g:.1f}",
                f"{cal.zero_offset:.2f}",
                f"{cal.calibration_factor:.6f}",
                f"{zero_noise_g:.4f}",
                f"{loaded_noise_g:.4f}",
                ""
                if result.return_to_zero_error_g is None
                else f"{result.return_to_zero_error_g:.4f}",
                "" if result.verify_error_g is None else f"{result.verify_error_g:.4f}",
            ]
        )


def _validate_calibration_params(
    mass_g: float,
    *,
    sample_count: int,
    tare_only: bool,
    allow_small_mass: bool,
    max_return_to_zero_g: float,
    settle_stddev_g: float,
    max_settle_s: float,
    verify_mass_g: float | None,
    expected_capacity_g: float | None,
    expected_mv_per_v: float | None,
) -> None:
    if isinstance(sample_count, bool) or sample_count < 1:
        raise ValueError(f"sample_count must be >= 1, got {sample_count!r}")
    if not math.isfinite(max_return_to_zero_g) or max_return_to_zero_g <= 0:
        raise ValueError(f"max_return_to_zero_g must be positive, got {max_return_to_zero_g!r}")
    if not math.isfinite(settle_stddev_g) or settle_stddev_g <= 0:
        raise ValueError(f"settle_stddev_g must be positive, got {settle_stddev_g!r}")
    if not math.isfinite(max_settle_s) or max_settle_s < 0:
        raise ValueError(f"max_settle_s must be non-negative, got {max_settle_s!r}")
    if verify_mass_g is not None and (not math.isfinite(verify_mass_g) or verify_mass_g <= 0):
        raise ValueError(f"verify_mass_g must be positive, got {verify_mass_g!r}")
    if (expected_capacity_g is None) != (expected_mv_per_v is None):
        raise ValueError(
            "expected_capacity_g and expected_mv_per_v must either both be set or both be omitted"
        )
    if expected_capacity_g is not None and (
        not math.isfinite(expected_capacity_g) or expected_capacity_g <= 0
    ):
        raise ValueError(f"expected_capacity_g must be positive, got {expected_capacity_g!r}")
    if expected_mv_per_v is not None and (
        not math.isfinite(expected_mv_per_v) or expected_mv_per_v <= 0
    ):
        raise ValueError(f"expected_mv_per_v must be positive, got {expected_mv_per_v!r}")

    if not tare_only:
        if mass_g <= 0 or not math.isfinite(mass_g):
            raise ValueError(f"Calibration mass must be positive, got {mass_g!r}")
        if mass_g < MIN_RECOMMENDED_MASS_G and not allow_small_mass:
            raise ValueError(
                f"Calibration mass {mass_g}g is below the {MIN_RECOMMENDED_MASS_G}g "
                "recommended minimum (use a 2000-5000g certified weight or pass "
                "--allow-small-mass to override)."
            )


def _complete_tare_only(
    existing: NAU7802Calibration,
    *,
    zero_raw: float,
    zero_std: float,
    revision: int,
    data_dir: str,
) -> BenchCalibrationResult:
    updated = update_zero_offset(existing, zero_raw, data_dir=data_dir, persist=False)
    saved_path = save_calibration(updated, data_dir=data_dir)
    return BenchCalibrationResult(
        calibration=updated,
        saved_path=saved_path,
        zero_stddev_counts=zero_std,
        loaded_stddev_counts=0.0,
        return_to_zero_error_g=None,
        verify_error_g=None,
        chip_revision=revision,
    )


def _pre_span_settle_stddev_counts(gain: int, settle_stddev_g: float) -> float:
    """Return a gain-scaled raw-count settling threshold before span is known."""
    return min(100.0, 40.0 * settle_stddev_g) * (gain / 64.0)


def _complete_two_point(
    chip: NAU7802Chip,
    *,
    data_dir: str,
    zero_raw: float,
    zero_std: float,
    revision: int,
    mass_g: float,
    gain: int,
    ldo_volts: float,
    sample_rate_sps: int,
    sample_count: int,
    verify_return_to_zero: bool,
    max_return_to_zero_g: float,
    settle_stddev_g: float,
    raw_settle_counts: float,
    max_settle_s: float,
    verify_mass_g: float | None,
    expected_capacity_g: float | None,
    expected_mv_per_v: float | None,
    theoretical_tolerance: float,
    prompt_fn: Callable[[str], str],
    output: TextIO,
    clock: Callable[[], float],
) -> BenchCalibrationResult:
    prompt_fn(
        f"Step 2: Place the certified {mass_g:.1f} g reference mass centered in the bin "
        "and close the lid. Press Enter to measure span..."
    )
    loaded_raw, loaded_std, loaded_settled = sample_settled_window(
        chip,
        sample_count,
        settle_stddev_counts=raw_settle_counts,
        max_settle_s=max_settle_s,
        clock=clock,
    )
    if not loaded_settled:
        print(
            f"  WARNING: Span reading did not settle below {raw_settle_counts:.1f} counts "
            f"within {max_settle_s:.1f} s.",
            file=output,
        )
    delta_counts = loaded_raw - zero_raw
    if delta_counts <= 0:
        raise ValueError(
            f"Non-positive span delta ({delta_counts:.2f} counts). Check load-cell "
            "excitation/signal wiring polarity (A+/A- or E+/E-) and verify weight is on scale."
        )
    factor = delta_counts / float(mass_g)
    if expected_capacity_g is not None and expected_mv_per_v is not None:
        expected = expected_counts_per_gram(
            capacity_g=expected_capacity_g,
            mv_per_v=expected_mv_per_v,
            gain=gain,
        )
        rel_err = abs(factor - expected) / expected
        if rel_err > theoretical_tolerance:
            raise ValueError(
                f"Computed calibration_factor={factor:.4f} counts/g deviates by "
                f"{rel_err * 100:.1f}% from theoretical {expected:.4f} counts/g "
                f"(tolerance ±{theoretical_tolerance * 100:.0f}%). Check mass entry, "
                "enclosure rubbing, or load-cell spec."
            )

    now_iso = utc_now_iso()
    calibration = NAU7802Calibration(
        calibration_factor=factor,
        zero_offset=zero_raw,
        gain=gain,
        ldo_volts=ldo_volts,
        sample_rate_sps=sample_rate_sps,
        calibration_mass_g=float(mass_g),
        calibrated_at_utc=now_iso,
        tared_at_utc=now_iso,
        source="bench_two_point",
    )
    print(
        f"  Captured loaded={loaded_raw:.2f} counts (stddev={loaded_std:.2f} counts) "
        f"-> calibration_factor={factor:.6f} counts/g "
        f"(noise={abs(loaded_std / factor):.3f} g).",
        file=output,
    )

    settle_stddev_counts = abs(settle_stddev_g * calibration.calibration_factor)
    return_err_g: float | None = None
    if verify_return_to_zero:
        prompt_fn(
            "Step 3: Remove the reference weight and close the lid. "
            "Press Enter to verify return-to-zero..."
        )
        rtz_raw, rtz_std, rtz_settled = sample_settled_window(
            chip,
            sample_count,
            settle_stddev_counts=settle_stddev_counts,
            max_settle_s=max_settle_s,
            clock=clock,
        )
        return_err_g = calibration.raw_to_grams(rtz_raw)
        rtz_noise_g = abs(rtz_std / calibration.calibration_factor)
        print(
            f"  Return-to-zero reading: {return_err_g:+.3f} g (noise={rtz_noise_g:.3f} g)",
            file=output,
        )
        if not rtz_settled:
            print(
                f"  WARNING: Return-to-zero reading did not settle below "
                f"{settle_stddev_g:.2f} g within {max_settle_s:.1f} s.",
                file=output,
            )
        if abs(return_err_g) > max_return_to_zero_g:
            raise ValueError(
                f"Return-to-zero error {return_err_g:+.3f} g exceeds "
                f"±{max_return_to_zero_g:.2f} g threshold; check for mechanical binding "
                "and re-run calibration."
            )

    verify_err_g: float | None = None
    if verify_mass_g is not None:
        prompt_fn(
            f"Step 4: Place the {verify_mass_g:.1f} g verification weight and close the lid. "
            "Press Enter to check accuracy..."
        )
        check_raw, _, _ = sample_settled_window(
            chip,
            sample_count,
            settle_stddev_counts=settle_stddev_counts,
            max_settle_s=max_settle_s,
            clock=clock,
        )
        measured_g = calibration.raw_to_grams(check_raw)
        verify_err_g = measured_g - verify_mass_g
        print(
            f"  Verification reading: {measured_g:.2f} g (error: {verify_err_g:+.2f} g)",
            file=output,
        )

    saved_path = save_calibration(calibration, data_dir=data_dir)
    return BenchCalibrationResult(
        calibration=calibration,
        saved_path=saved_path,
        zero_stddev_counts=zero_std,
        loaded_stddev_counts=loaded_std,
        return_to_zero_error_g=return_err_g,
        verify_error_g=verify_err_g,
        chip_revision=revision,
    )


def _report_and_record_result(
    result: BenchCalibrationResult,
    *,
    qc_csv: str | None,
    bin_label: str,
    output: TextIO,
    tare_only: bool,
) -> None:
    if tare_only:
        print(f"Updated zero_offset saved to {result.saved_path}", file=output)
    else:
        print(f"\nSaved per-device calibration to {result.saved_path}", file=output)
    print(
        "\nOpenBalena backup environment variables:\n"
        + format_balena_backup_env(result.calibration),
        file=output,
    )
    if qc_csv:
        _append_qc_csv(qc_csv, bin_label=bin_label, result=result)
        print(f"Appended QC record to {qc_csv}", file=output)


def run_bench_calibration(
    chip: NAU7802Chip,
    *,
    data_dir: str = "../data",
    mass_g: float = DEFAULT_MASS_G,
    gain: int = DEFAULT_GAIN,
    ldo_volts: float = DEFAULT_LDO_VOLTS,
    sample_rate_sps: int = DEFAULT_SAMPLE_RATE_SPS,
    sample_count: int = DEFAULT_SAMPLE_COUNT,
    tare_only: bool = False,
    allow_small_mass: bool = False,
    verify_return_to_zero: bool = True,
    max_return_to_zero_g: float = DEFAULT_MAX_RETURN_TO_ZERO_G,
    settle_stddev_g: float = DEFAULT_SETTLE_STDDEV_G,
    max_settle_s: float = DEFAULT_SETTLE_TIMEOUT_S,
    verify_mass_g: float | None = None,
    expected_capacity_g: float | None = None,
    expected_mv_per_v: float | None = None,
    theoretical_tolerance: float = DEFAULT_THEORETICAL_TOLERANCE,
    qc_csv: str | None = None,
    bin_label: str = "unlabeled-bin",
    prompt_fn: Callable[[str], str] = input,
    output: TextIO = sys.stdout,
    clock: Callable[[], float] = time.monotonic,
) -> BenchCalibrationResult:
    """Execute the guided 2-point calibration or empty-bin tare workflow."""
    _validate_calibration_params(
        mass_g,
        sample_count=sample_count,
        tare_only=tare_only,
        allow_small_mass=allow_small_mass,
        max_return_to_zero_g=max_return_to_zero_g,
        settle_stddev_g=settle_stddev_g,
        max_settle_s=max_settle_s,
        verify_mass_g=verify_mass_g,
        expected_capacity_g=expected_capacity_g,
        expected_mv_per_v=expected_mv_per_v,
    )

    existing = load_calibration_file(data_dir)
    if tare_only:
        if existing is None:
            raise ValueError(
                f"Cannot run --tare-only without an existing calibration file in {data_dir}"
            )
        gain = existing.gain
        ldo_volts = existing.ldo_volts
        sample_rate_sps = existing.sample_rate_sps

    revision = chip.initialize(
        gain=gain,
        ldo_volts=ldo_volts,
        sample_rate_sps=sample_rate_sps,
    )
    print(
        f"NAU7802 initialized (rev=0x{revision:02x}, ldo={ldo_volts:.1f}V, "
        f"gain={gain}, sps={sample_rate_sps}).",
        file=output,
    )
    if revision != EXPECTED_REVISION_CODE:
        print(
            f"WARNING: Expected NAU7802 revision 0x{EXPECTED_REVISION_CODE:02x}, "
            f"read 0x{revision:02x}.",
            file=output,
        )

    prompt_fn(
        "Step 1: Ensure the bin is EMPTY (liner installed, lid closed). "
        "Press Enter to measure zero offset..."
    )
    raw_settle_counts = _pre_span_settle_stddev_counts(gain, settle_stddev_g)
    zero_raw, zero_std, zero_settled = sample_settled_window(
        chip,
        sample_count,
        settle_stddev_counts=raw_settle_counts,
        max_settle_s=max_settle_s,
        clock=clock,
    )
    print(
        f"  Captured zero_offset={zero_raw:.2f} counts (stddev={zero_std:.2f} counts).",
        file=output,
    )
    if not zero_settled:
        print(
            f"  WARNING: Zero-offset reading did not settle below {raw_settle_counts:.1f} counts "
            f"within {max_settle_s:.1f} s.",
            file=output,
        )

    if tare_only:
        if existing is None:
            raise RuntimeError("Missing existing calibration for tare-only completion")
        result = _complete_tare_only(
            existing,
            zero_raw=zero_raw,
            zero_std=zero_std,
            revision=revision,
            data_dir=data_dir,
        )
    else:
        result = _complete_two_point(
            chip,
            data_dir=data_dir,
            zero_raw=zero_raw,
            zero_std=zero_std,
            revision=revision,
            mass_g=mass_g,
            gain=gain,
            ldo_volts=ldo_volts,
            sample_rate_sps=sample_rate_sps,
            sample_count=sample_count,
            verify_return_to_zero=verify_return_to_zero,
            max_return_to_zero_g=max_return_to_zero_g,
            settle_stddev_g=settle_stddev_g,
            raw_settle_counts=raw_settle_counts,
            max_settle_s=max_settle_s,
            verify_mass_g=verify_mass_g,
            expected_capacity_g=expected_capacity_g,
            expected_mv_per_v=expected_mv_per_v,
            theoretical_tolerance=theoretical_tolerance,
            prompt_fn=prompt_fn,
            output=output,
            clock=clock,
        )

    _report_and_record_result(
        result,
        qc_csv=qc_csv,
        bin_label=bin_label,
        output=output,
        tare_only=tare_only,
    )
    return result


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Guided 2-point bench calibration and empty-bin tare for NAU7802."
    )
    parser.add_argument(
        "--mass-g",
        type=float,
        default=DEFAULT_MASS_G,
        help="Certified reference weight in grams (recommended 2000-5000 g).",
    )
    parser.add_argument(
        "--allow-small-mass",
        action="store_true",
        help="Allow calibration masses below 500 g (not recommended for fleet bins).",
    )
    parser.add_argument("--gain", type=int, default=DEFAULT_GAIN, help="PGA gain (default: 64).")
    parser.add_argument(
        "--ldo", type=float, default=DEFAULT_LDO_VOLTS, help="Internal LDO voltage (default: 3.0)."
    )
    parser.add_argument(
        "--sps", type=int, default=DEFAULT_SAMPLE_RATE_SPS, help="Sample rate in SPS (default: 10)."
    )
    parser.add_argument(
        "--samples",
        type=int,
        default=DEFAULT_SAMPLE_COUNT,
        help="Samples averaged per stage (default: 30).",
    )
    parser.add_argument(
        "--data-dir", default="../data", help="Persistent data directory (default: ../data)."
    )
    parser.add_argument("--bus", type=int, default=1, help="Linux I2C bus number (default: 1).")
    parser.add_argument(
        "--address",
        type=lambda s: int(s, 0),
        default=DEVICE_ADDRESS,
        help="I2C address (default: 0x2A).",
    )
    parser.add_argument(
        "--tare-only",
        action="store_true",
        help="Update only empty-bin zero_offset while preserving calibration_factor.",
    )
    parser.add_argument(
        "--skip-rtz", action="store_true", help="Skip return-to-zero verification step."
    )
    parser.add_argument(
        "--max-rtz-g",
        type=float,
        default=DEFAULT_MAX_RETURN_TO_ZERO_G,
        help="Max allowed return-to-zero error in grams (default: 3.0).",
    )
    parser.add_argument(
        "--settle-stddev-g",
        type=float,
        default=DEFAULT_SETTLE_STDDEV_G,
        help="Settling noise threshold in grams for RTZ/verification (default: 1.0).",
    )
    parser.add_argument(
        "--settle-timeout-s",
        type=float,
        default=DEFAULT_SETTLE_TIMEOUT_S,
        help="Max extra seconds to wait for RTZ/verification settling (default: 8.0).",
    )
    parser.add_argument(
        "--verify-mass-g",
        type=float,
        default=None,
        help="Optional check weight in grams for post-calibration verification.",
    )
    parser.add_argument(
        "--expected-capacity-g",
        type=float,
        default=None,
        help="Load cell rated capacity in grams for theoretical sanity check.",
    )
    parser.add_argument(
        "--expected-mv-per-v",
        type=float,
        default=None,
        help="Load cell nominal sensitivity in mV/V for theoretical sanity check.",
    )
    parser.add_argument(
        "--qc-csv", default=None, help="Optional CSV path to append a sanitized bench QC row."
    )
    parser.add_argument(
        "--bin-label",
        default="unlabeled-bin",
        help="Sanitized bin identifier for the bench QC CSV.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    chip = NAU7802Chip(
        bus_number=args.bus,
        address=args.address,
        lock=I2CBusLock(DEFAULT_I2C_LOCK_PATH),
    )
    try:
        with chip:
            run_bench_calibration(
                chip,
                data_dir=args.data_dir,
                mass_g=args.mass_g,
                gain=args.gain,
                ldo_volts=args.ldo,
                sample_rate_sps=args.sps,
                sample_count=args.samples,
                tare_only=args.tare_only,
                allow_small_mass=args.allow_small_mass,
                verify_return_to_zero=not args.skip_rtz,
                max_return_to_zero_g=args.max_rtz_g,
                settle_stddev_g=args.settle_stddev_g,
                max_settle_s=args.settle_timeout_s,
                verify_mass_g=args.verify_mass_g,
                expected_capacity_g=args.expected_capacity_g,
                expected_mv_per_v=args.expected_mv_per_v,
                qc_csv=args.qc_csv,
                bin_label=args.bin_label,
            )
    except (NAU7802Error, ValueError, OSError, KeyboardInterrupt) as exc:
        print(f"Calibration aborted: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
