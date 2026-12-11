"""
NAU7802 load-cell sensor driver backed by the first-party smbus2 register chip.

Provides:
- Cross-process / thread-safe I2C bus locking via an injectable lock (defaults
  to ``I2CBusLock("/tmp/i2c1.lock")``).
- Persistent per-device calibration resolution (``/firmware/data/calibration/nau7802.json``
  -> OpenBalena env vars -> fallback factor) with coupled PGA gain tracking.
- Rolling trimmed-mean filtering and settling detection (``settled``, ``weight_stddev``).
- Explicit error accounting (``healthy``) without emitting phantom 0-count weights.
- Safe online internal AFE recalibration (``RECALIBRATE_INTERNAL``) that preserves
  loaded compost weight, plus explicit empty-bin ``TARE`` persistence.
"""

from __future__ import annotations

from collections import deque
from contextlib import AbstractContextManager
import logging
import math
from multiprocessing import Event, Value
import time
from typing import Any, Callable, Mapping

from drivers.DriverBase import DriverBase
from drivers.sensors.nau7802_chip import (
    DEVICE_ADDRESS,
    EXPECTED_REVISION_CODE,
    NAU7802Chip,
    NAU7802Error,
)
from helpers.i2c_lock import DEFAULT_I2C_LOCK_PATH, I2CBusLock
from helpers.nau7802_calibration import (
    NAU7802Calibration,
    resolve_calibration,
    save_calibration,
    update_zero_offset,
)

DEFAULT_WINDOW_SIZE = 20
DEFAULT_MIN_SETTLE_SAMPLES = 10
DEFAULT_TRIM_FRACTION = 0.2
DEFAULT_SETTLE_STDDEV_G = 2.0
DEFAULT_MAX_CONSECUTIVE_ERRORS = 5
DEFAULT_RECONNECT_BACKOFF_S = 5.0
DEFAULT_SEED_SAMPLES = 5
DEFAULT_TARE_SAMPLES = 30
DEFAULT_CALIBRATION_MASS_G = 2000.0


class ScaleFilter:
    """Rolling trimmed-mean outlier filter and recent-window settling detector."""

    def __init__(
        self,
        *,
        window_size: int = DEFAULT_WINDOW_SIZE,
        min_settle_samples: int = DEFAULT_MIN_SETTLE_SAMPLES,
        trim_fraction: float = DEFAULT_TRIM_FRACTION,
    ) -> None:
        if window_size < 1:
            raise ValueError("window_size must be >= 1")
        if min_settle_samples < 1 or min_settle_samples > window_size:
            raise ValueError("min_settle_samples must be in [1, window_size]")
        if not (0.0 <= trim_fraction < 0.5):
            raise ValueError("trim_fraction must be in [0.0, 0.5)")
        self.window_size = window_size
        self.min_settle_samples = min_settle_samples
        self.trim_fraction = trim_fraction
        self._samples: deque[int] = deque(maxlen=window_size)

    def add(self, raw_counts: int) -> None:
        self._samples.append(int(raw_counts))

    def clear(self) -> None:
        self._samples.clear()

    def __len__(self) -> int:
        return len(self._samples)

    @property
    def has_settle_window(self) -> bool:
        return len(self._samples) >= self.min_settle_samples

    def trimmed_mean(self) -> float:
        if not self._samples:
            raise ValueError("ScaleFilter has no samples")
        ordered = sorted(self._samples)
        trim = int(len(ordered) * self.trim_fraction)
        if trim > 0 and (len(ordered) - 2 * trim) >= 1:
            core = ordered[trim:-trim]
        else:
            core = ordered
        return sum(core) / len(core)

    def recent_stddev(self) -> float:
        """Return population standard deviation over the most recent settle window."""
        if len(self._samples) < 2:
            return 0.0
        recent = list(self._samples)[-self.min_settle_samples :]
        mean = sum(recent) / len(recent)
        variance = sum((x - mean) ** 2 for x in recent) / len(recent)
        return math.sqrt(variance)


class NAU7802(DriverBase):
    """Managed DriverBase wrapper around ``NAU7802Chip`` for compost bin weighing."""

    def __init__(
        self,
        calibration_factor: float | None = None,
        *,
        data_dir: str = "../data",
        fallback_file: str | None = "CalibrationDetails.json",
        bus_number: int = 1,
        address: int = DEVICE_ADDRESS,
        chip_factory: Callable[..., NAU7802Chip] | None = None,
        i2c_lock: AbstractContextManager[Any] | None = None,
        lock_path: str = DEFAULT_I2C_LOCK_PATH,
        window_size: int = DEFAULT_WINDOW_SIZE,
        min_settle_samples: int = DEFAULT_MIN_SETTLE_SAMPLES,
        trim_fraction: float = DEFAULT_TRIM_FRACTION,
        settle_stddev_g: float = DEFAULT_SETTLE_STDDEV_G,
        max_consecutive_errors: int = DEFAULT_MAX_CONSECUTIVE_ERRORS,
        reconnect_backoff_s: float = DEFAULT_RECONNECT_BACKOFF_S,
        seed_samples: int = DEFAULT_SEED_SAMPLES,
        tare_samples: int = DEFAULT_TARE_SAMPLES,
        environ: Mapping[str, str] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        super().__init__("NAU7802")

        if calibration_factor == 0:
            logging.warning(
                "NAU7802 received calibration_factor=0; ignoring and falling back to calibration store."
            )
            calibration_factor = None

        self._fallback_factor = calibration_factor
        self._data_dir = data_dir
        self._fallback_file = fallback_file
        self._bus_number = bus_number
        self._address = address
        self._chip_factory = chip_factory
        self._i2c_lock = i2c_lock
        self._lock_path = lock_path
        self._environ = environ
        self._clock = clock
        self._sleep = sleeper

        self.settle_stddev_g = float(settle_stddev_g)
        self.max_consecutive_errors = max(1, int(max_consecutive_errors))
        self.reconnect_backoff_s = max(0.0, float(reconnect_backoff_s))
        self.seed_samples = max(0, int(seed_samples))
        self.tare_samples = max(1, int(tare_samples))

        self._filter = ScaleFilter(
            window_size=window_size,
            min_settle_samples=min_settle_samples,
            trim_fraction=trim_fraction,
        )
        self.chip: NAU7802Chip | None = None
        self.calibration: NAU7802Calibration | None = None
        self.collectedData = 0.0
        self.lastWeight = 0.0
        self._consecutive_errors = 0
        self._last_reconnect_at: float | None = None

        # How much additional weight triggers WEIGHT_CHANGE when enabled
        self.WEIGHT_THRESHOLD = 1.5
        self.weightDetectedLastTime = False

        self.events = {
            "WEIGHT_CHANGE": Event(),
            "CALIBRATE": Event(),
            "TARE": Event(),
            "RECALIBRATE_INTERNAL": Event(),
        }

    def _set_shared(self, key: str, value: float | int) -> None:
        if getattr(self, "data", None) and key in self.data:
            self.data[key].value = value

    def _build_chip(self) -> NAU7802Chip:
        lock = (
            self._i2c_lock
            if self._i2c_lock is not None
            else I2CBusLock(self._lock_path)
        )
        if self._chip_factory is not None:
            return self._chip_factory(
                bus_number=self._bus_number,
                address=self._address,
                lock=lock,
                clock=self._clock,
                sleeper=self._sleep,
            )
        return NAU7802Chip(
            bus_number=self._bus_number,
            address=self._address,
            lock=lock,
            clock=self._clock,
            sleeper=self._sleep,
        )

    def _sample_timeout_s(self) -> float:
        sps = self.calibration.sample_rate_sps if self.calibration else 10
        return max(0.5, 4.0 / sps)

    def _poll_interval_s(self) -> float:
        sps = self.calibration.sample_rate_sps if self.calibration else 10
        return min(0.02, max(0.002, 0.2 / sps))

    def _publish_filter_state(self) -> float:
        assert self.calibration is not None
        avg_raw = self._filter.trimmed_mean()
        weight_g = self.calibration.raw_to_grams(avg_raw)
        stddev_g = abs(
            self._filter.recent_stddev() / self.calibration.calibration_factor
        )
        settled = int(
            self._filter.has_settle_window and stddev_g <= self.settle_stddev_g
        )

        self.lastWeight = self.collectedData
        self.collectedData = weight_g
        self._set_shared("weight", weight_g)
        self._set_shared("raw_adc", avg_raw)
        self._set_shared("weight_stddev", stddev_g)
        self._set_shared("settled", settled)
        return weight_g

    def _seed_initial_window(self) -> None:
        if self.chip is None or self.seed_samples <= 0:
            return
        self._filter.clear()
        timeout_s = self._sample_timeout_s()
        poll_s = self._poll_interval_s()
        for _ in range(self.seed_samples):
            raw = self.chip.wait_and_read(
                timeout_s=timeout_s, poll_interval_s=poll_s
            )
            self._filter.add(raw)
        self._publish_filter_state()

    def initialize(self) -> bool:
        """Resolve calibration, initialize NAU7802 registers, and seed readings.

        Does NOT tare the scale so existing compost weight survives reboots.
        """
        try:
            self.calibration = resolve_calibration(
                data_dir=self._data_dir,
                fallback_factor=self._fallback_factor,
                fallback_file=self._fallback_file,
                environ=self._environ,
            )
        except ValueError as exc:
            logging.error("NAU7802 calibration configuration invalid: %s", exc)
            self.initialized = False
            self._set_shared("initialized", 0)
            self._set_shared("healthy", 0)
            return False

        self.setLoopTime(1.0 / self.calibration.sample_rate_sps)
        chip = self._build_chip()
        try:
            revision = chip.initialize(
                gain=self.calibration.gain,
                ldo_volts=self.calibration.ldo_volts,
                sample_rate_sps=self.calibration.sample_rate_sps,
            )
            if revision != EXPECTED_REVISION_CODE:
                logging.warning(
                    "Unexpected NAU7802 revision code 0x%02x (expected 0x%02x)",
                    revision,
                    EXPECTED_REVISION_CODE,
                )
            self.chip = chip
            self._consecutive_errors = 0
            self._seed_initial_window()
        except (NAU7802Error, ValueError, OSError) as exc:
            logging.error("Failed to initialize NAU7802: %s", exc)
            try:
                chip.close()
            except Exception:
                pass
            self.chip = None
            self.initialized = False
            self._set_shared("initialized", 0)
            self._set_shared("healthy", 0)
            self._set_shared("settled", 0)
            return False

        self.initialized = True
        self._set_shared("initialized", 1)
        self._set_shared("healthy", 1)
        logging.info(
            "Connected to NAU7802 (rev=0x%02x, ldo=%.1fV, gain=%d, sps=%d, cal_source=%s)",
            revision,
            self.calibration.ldo_volts,
            self.calibration.gain,
            self.calibration.sample_rate_sps,
            self.calibration.source,
        )
        return True

    def _try_reconnect(self) -> bool:
        now = self._clock()
        if (
            self._last_reconnect_at is not None
            and (now - self._last_reconnect_at) < self.reconnect_backoff_s
        ):
            return False
        self._last_reconnect_at = now
        if self.chip is not None:
            try:
                self.chip.close()
            except Exception:
                pass
            self.chip = None
        logging.info("Attempting NAU7802 recovery re-initialization...")
        return self.initialize()

    def _record_read_error(self, exc: Exception) -> None:
        self._consecutive_errors += 1
        self._set_shared("settled", 0)
        if self._consecutive_errors >= self.max_consecutive_errors:
            if self._consecutive_errors == self.max_consecutive_errors:
                logging.error(
                    "NAU7802 marked unhealthy after %d consecutive errors: %s",
                    self._consecutive_errors,
                    exc,
                )
            self._set_shared("healthy", 0)
            self._try_reconnect()
        else:
            logging.warning(
                "NAU7802 read failed (%d/%d): %s",
                self._consecutive_errors,
                self.max_consecutive_errors,
                exc,
            )

    def measure(self) -> None:
        """Process control events or acquire one paced conversion into the filter."""
        if not self.initialized or self.chip is None or self.calibration is None:
            if self._consecutive_errors >= self.max_consecutive_errors:
                self._try_reconnect()
            return

        if self.getEvent("CALIBRATE").is_set():
            try:
                self.calibrate()
            finally:
                self.getEvent("CALIBRATE").clear()
            return

        if self.getEvent("TARE").is_set():
            try:
                self.tareScale()
            finally:
                self.getEvent("TARE").clear()
            return

        if self.getEvent("RECALIBRATE_INTERNAL").is_set():
            try:
                self.recalibrate_internal()
            finally:
                self.getEvent("RECALIBRATE_INTERNAL").clear()
            return

        try:
            raw = self.chip.wait_and_read(
                timeout_s=self._sample_timeout_s(),
                poll_interval_s=self._poll_interval_s(),
            )
        except NAU7802Error as exc:
            self._record_read_error(exc)
            return

        self._consecutive_errors = 0
        self._set_shared("healthy", 1)
        self._filter.add(raw)
        self._publish_filter_state()

    def _collect_trimmed_raw(self, sample_count: int) -> float:
        if self.chip is None:
            raise NAU7802Error("NAU7802 chip is not initialized")
        collector = ScaleFilter(
            window_size=sample_count,
            min_settle_samples=min(sample_count, DEFAULT_MIN_SETTLE_SAMPLES),
            trim_fraction=self._filter.trim_fraction,
        )
        timeout_s = self._sample_timeout_s()
        poll_s = self._poll_interval_s()
        for _ in range(sample_count):
            collector.add(
                self.chip.wait_and_read(timeout_s=timeout_s, poll_interval_s=poll_s)
            )
        return collector.trimmed_mean()

    def tareScale(self) -> bool:
        """Explicitly zero the scale (bin must be empty) and persist zero_offset."""
        if not self.initialized or self.chip is None or self.calibration is None:
            logging.error("Cannot tare NAU7802: sensor is not initialized")
            return False

        logging.info("Taring NAU7802 across %d samples...", self.tare_samples)
        try:
            zero_raw = self._collect_trimmed_raw(self.tare_samples)
            self.calibration = update_zero_offset(
                self.calibration,
                zero_raw,
                data_dir=self._data_dir,
            )
        except (NAU7802Error, OSError, ValueError) as exc:
            logging.error("NAU7802 tare failed: %s", exc)
            self._record_read_error(exc)
            return False

        self._filter.clear()
        self.lastWeight = self.collectedData
        self.collectedData = 0.0
        self._set_shared("weight", 0.0)
        self._set_shared("raw_adc", zero_raw)
        self._set_shared("weight_stddev", 0.0)
        self._set_shared("settled", 1)
        self._set_shared("healthy", 1)
        self._consecutive_errors = 0
        logging.info(
            "NAU7802 tare persisted (zero_offset=%.2f, factor=%.4f, gain=%d)",
            self.calibration.zero_offset,
            self.calibration.calibration_factor,
            self.calibration.gain,
        )
        return True

    def recalibrate_internal(self) -> bool:
        """Run safe internal PGA offset calibration without disturbing loaded weight."""
        if not self.initialized or self.chip is None or self.calibration is None:
            logging.error("Cannot run internal AFE calibration: NAU7802 not initialized")
            return False
        try:
            self.chip.calibrate_internal(
                timeout_s=1.0,
                flush_samples=5,
                sample_timeout_s=self._sample_timeout_s(),
            )
            self._seed_initial_window()
        except NAU7802Error as exc:
            logging.error("NAU7802 internal AFE recalibration failed: %s", exc)
            self._record_read_error(exc)
            return False
        self._consecutive_errors = 0
        self._set_shared("healthy", 1)
        logging.info("NAU7802 internal AFE recalibration complete")
        return True

    def calibrate(self, mass_g: float = DEFAULT_CALIBRATION_MASS_G) -> bool:
        """Perform an interactive 2-point calibration and persist to calibration store."""
        if not self.initialized or self.chip is None or self.calibration is None:
            logging.error("Cannot calibrate NAU7802: sensor is not initialized")
            return False
        if mass_g <= 0:
            raise ValueError("Calibration mass_g must be positive")

        logging.info(
            "Remove any weight present on the scale. Waiting 10 seconds before zero..."
        )
        self._sleep(10)
        if not self.tareScale():
            return False

        logging.info(
            "Place %.1f g reference weight on scale. Waiting 10 seconds...", mass_g
        )
        self._sleep(10)
        try:
            loaded_raw = self._collect_trimmed_raw(self.tare_samples)
            factor = (loaded_raw - self.calibration.zero_offset) / float(mass_g)
            if factor == 0.0 or not math.isfinite(factor):
                raise ValueError(f"Invalid computed calibration factor: {factor!r}")
            updated = NAU7802Calibration(
                calibration_factor=factor,
                zero_offset=self.calibration.zero_offset,
                gain=self.calibration.gain,
                ldo_volts=self.calibration.ldo_volts,
                sample_rate_sps=self.calibration.sample_rate_sps,
                calibration_mass_g=float(mass_g),
                source="driver_calibrate",
            )
            save_calibration(updated, data_dir=self._data_dir)
            self.calibration = updated
            self._seed_initial_window()
        except (NAU7802Error, OSError, ValueError) as exc:
            logging.error("NAU7802 calibration failed: %s", exc)
            return False

        logging.info(
            "NAU7802 calibration persisted (factor=%.6f counts/g, zero=%.2f, gain=%d)",
            self.calibration.calibration_factor,
            self.calibration.zero_offset,
            self.calibration.gain,
        )
        return True

    def determineEventState(self) -> None:
        if (
            abs(self.collectedData - self.lastWeight) > self.WEIGHT_THRESHOLD
            and not self.weightDetectedLastTime
        ):
            self.getEvent("WEIGHT_CHANGE").set()
            self.weightDetectedLastTime = True
        elif self.weightDetectedLastTime:
            self.weightDetectedLastTime = False

    def createDataDict(self):
        self.data = {
            "weight": Value("d", 0.0),
            "weight_delta": Value("d", 0.0),
            "raw_adc": Value("d", 0.0),
            "weight_stddev": Value("d", 0.0),
            "settled": Value("i", 0),
            "healthy": Value("i", 0),
            "initialized": Value("i", 0),
        }
        return self.data

    def kill(self) -> None:
        chip = self.chip
        self.chip = None
        if chip is not None:
            try:
                chip.close()
            except Exception as exc:
                logging.warning("Error closing NAU7802 chip: %s", exc)
        self.initialized = False
        self._set_shared("initialized", 0)
        self._set_shared("healthy", 0)
        self._set_shared("settled", 0)
