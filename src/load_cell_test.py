"""Manual hardware test script for the first-party NAU7802 chip driver."""

from __future__ import annotations

import os
import sys

from drivers.sensors.NAU7802 import ScaleFilter
from drivers.sensors.nau7802_chip import NAU7802Chip, NAU7802Error
from helpers.i2c_lock import DEFAULT_I2C_LOCK_PATH, I2CBusLock
from helpers.nau7802_calibration import resolve_calibration


def main() -> int:
    os.chdir(os.path.dirname(os.path.abspath(__file__)))
    cal = resolve_calibration(
        data_dir="../data",
        fallback_file="CalibrationDetails.json",
    )
    print(
        f"Loaded calibration (source={cal.source}, gain={cal.gain}, "
        f"ldo={cal.ldo_volts:.1f}V, sps={cal.sample_rate_sps}, "
        f"factor={cal.calibration_factor:.4f} counts/g, zero={cal.zero_offset:.2f})"
    )

    scale_filter = ScaleFilter(window_size=10, min_settle_samples=10)
    chip = NAU7802Chip(lock=I2CBusLock(DEFAULT_I2C_LOCK_PATH))
    try:
        with chip:
            rev = chip.initialize(
                gain=cal.gain,
                ldo_volts=cal.ldo_volts,
                sample_rate_sps=cal.sample_rate_sps,
            )
            print(f"Connected to NAU7802 (revision=0x{rev:02x})")
            while True:
                raw = chip.wait_and_read(timeout_s=max(0.5, 4.0 / cal.sample_rate_sps))
                scale_filter.add(raw)
                avg_raw = scale_filter.trimmed_mean()
                mass_g = cal.raw_to_grams(avg_raw)
                print(f"Mass is {mass_g:.2f} g (raw={avg_raw:.1f})")
    except KeyboardInterrupt:
        return 0
    except NAU7802Error as exc:
        print(f"NAU7802 error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
