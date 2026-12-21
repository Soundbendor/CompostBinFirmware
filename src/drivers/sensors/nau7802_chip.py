"""
First-party smbus2 register driver for the Nuvoton NAU7802 24-bit bridge ADC.

Replaces the unmaintained ``pynau7802`` package with:
- Zero import-time or constructor-time hardware access (workstation mockable).
- Strict exception propagation instead of silent ``-1`` / ``False`` / ``0`` errors.
- Datasheet-compliant initialization (3.0 V LDO for 3.3 V Pi rails, chopper
  clock disable, 330 pF PGA bypass capacitor, internal AFE calibration, and
  post-configuration conversion flushing).
- Injectable bus lock so transactions serialize cleanly on shared ``/dev/i2c-1``.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext, suppress
from enum import IntEnum
from types import TracebackType
from typing import Any, Protocol, TypeVar

_T = TypeVar("_T")

DEVICE_ADDRESS = 0x2A
EXPECTED_REVISION_CODE = 0x0F
MIN_SAMPLE_TIMEOUT_S = 1.5
DEFAULT_LDO_SETTLE_S = 0.5
DEFAULT_INIT_FLUSH_SAMPLES = 10

# Register map (Nuvoton NAU7802 Datasheet §10)
REG_PU_CTRL = 0x00
REG_CTRL1 = 0x01
REG_CTRL2 = 0x02
REG_ADCO_B2 = 0x12
REG_ADC = 0x15
REG_PGA_PWR = 0x1C
REG_DEVICE_REV = 0x1F

# PU_CTRL (0x00) bit positions
BIT_PU_CTRL_RR = 0
BIT_PU_CTRL_PUD = 1
BIT_PU_CTRL_PUA = 2
BIT_PU_CTRL_PUR = 3
BIT_PU_CTRL_CR = 5
BIT_PU_CTRL_AVDDS = 7

# CTRL2 (0x02) bit positions
BIT_CTRL2_CALS = 2
BIT_CTRL2_CAL_ERROR = 3
BIT_CTRL2_CHS = 7

# PGA_PWR (0x1C) bit positions
BIT_PGA_PWR_CAP_EN = 7

# ADC (0x15) setting to disable chopper clock per datasheet §9.1
ADC_CHOPPER_DISABLED = 0x30

# Signed 24-bit ADC bounds: [-2^23, 2^23 - 1]
ADC_SATURATION_ABS = (1 << 23) - 1  # 8_388_607

GAIN_TO_BITS: dict[int, int] = {
    1: 0b000,
    2: 0b001,
    4: 0b010,
    8: 0b011,
    16: 0b100,
    32: 0b101,
    64: 0b110,
    128: 0b111,
}

LDO_VOLTS_TO_BITS: dict[float, int] = {
    4.5: 0b000,
    4.2: 0b001,
    3.9: 0b010,
    3.6: 0b011,
    3.3: 0b100,
    3.0: 0b101,
    2.7: 0b110,
    2.4: 0b111,
}

SPS_TO_BITS: dict[int, int] = {
    10: 0b000,
    20: 0b001,
    40: 0b010,
    80: 0b011,
    320: 0b111,
}


def sample_timeout_for_sps(sample_rate_sps: int) -> float:
    """Return a bounded conversion timeout that tolerates shared I2C lock contention."""
    return max(MIN_SAMPLE_TIMEOUT_S, 4.0 / sample_rate_sps)


def poll_interval_for_sps(sample_rate_sps: int) -> float:
    """Return a polling interval scaled to the configured ADC sample rate."""
    return min(0.02, max(0.002, 0.2 / sample_rate_sps))


def validate_gain(gain: int) -> int:
    """Validate PGA gain (1, 2, 4, 8, 16, 32, 64, or 128)."""
    if isinstance(gain, bool) or not isinstance(gain, int) or gain not in GAIN_TO_BITS:
        valid = ", ".join(str(g) for g in sorted(GAIN_TO_BITS))
        raise ValueError(f"Unsupported NAU7802 gain {gain!r}; valid: {valid}")
    return gain


def validate_ldo_volts(ldo_volts: float) -> float:
    """Validate internal LDO output voltage and round to 0.1 V."""
    if isinstance(ldo_volts, bool):
        raise ValueError(f"Unsupported NAU7802 LDO voltage {ldo_volts!r}")
    parsed = float(ldo_volts)
    if not math.isfinite(parsed):
        raise ValueError(f"Unsupported NAU7802 LDO voltage {ldo_volts!r}")
    rounded = round(parsed, 1)
    if rounded not in LDO_VOLTS_TO_BITS:
        valid = ", ".join(f"{v:.1f}" for v in sorted(LDO_VOLTS_TO_BITS))
        raise ValueError(f"Unsupported NAU7802 LDO voltage {ldo_volts!r}; valid: {valid}")
    return rounded


def validate_sample_rate(sample_rate_sps: int) -> int:
    """Validate ADC conversion rate (10, 20, 40, 80, or 320 SPS)."""
    if (
        isinstance(sample_rate_sps, bool)
        or not isinstance(sample_rate_sps, int)
        or sample_rate_sps not in SPS_TO_BITS
    ):
        valid = ", ".join(str(s) for s in sorted(SPS_TO_BITS))
        raise ValueError(f"Unsupported NAU7802 sample rate {sample_rate_sps!r}; valid: {valid}")
    return sample_rate_sps


def validate_channel(channel: int) -> int:
    """Validate differential input channel (1 or 2)."""
    if isinstance(channel, bool) or channel not in (1, 2):
        raise ValueError(f"Unsupported NAU7802 channel {channel!r}; expected 1 or 2")
    return channel


class CalibrationMode(IntEnum):
    """CTRL2.CALMOD[1:0] calibration modes."""

    INTERNAL = 0b00  # Disconnects external inputs; safe with weight on scale
    OFFSET = 0b10  # External system offset calibration (scale must be empty)
    GAIN = 0b11  # External system gain calibration


class NAU7802Error(RuntimeError):
    """Base error for NAU7802 hardware failures."""


class NAU7802IOError(NAU7802Error):
    """Raised when an I2C transaction fails (e.g., NACK or bus error)."""


class NAU7802TimeoutError(NAU7802Error):
    """Raised when polling PUR, CALS, or CR exceeds its deadline."""


class NAU7802CalibrationError(NAU7802Error):
    """Raised when the NAU7802 reports CAL_ERROR after AFE calibration."""


class NAU7802SaturationError(NAU7802Error):
    """Raised when a raw 24-bit ADC reading hits the positive or negative rail."""


class SMBusProtocol(Protocol):
    def read_byte(self, i2c_addr: int, force: bool | None = None) -> int: ...

    def read_byte_data(self, i2c_addr: int, register: int, force: bool | None = None) -> int: ...

    def write_byte_data(
        self, i2c_addr: int, register: int, value: int, force: bool | None = None
    ) -> None: ...

    def read_i2c_block_data(
        self, i2c_addr: int, register: int, length: int, force: bool | None = None
    ) -> list[int]: ...

    def close(self) -> None: ...


def _default_bus_factory(bus_number: int) -> SMBusProtocol:
    import smbus2

    return smbus2.SMBus(bus_number)


class NAU7802Chip:
    """Low-level register interface to a Nuvoton NAU7802 ADC over I2C."""

    def __init__(
        self,
        *,
        bus_number: int = 1,
        address: int = DEVICE_ADDRESS,
        bus: SMBusProtocol | None = None,
        bus_factory: Callable[[int], SMBusProtocol] | None = None,
        lock: AbstractContextManager[Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.bus_number = bus_number
        self.address = address
        self._bus: SMBusProtocol | None = bus
        self._owns_bus = bus is None
        self._bus_factory = bus_factory or _default_bus_factory
        self._lock: AbstractContextManager[Any] = lock if lock is not None else nullcontext()
        self._clock = clock
        self._sleep = sleeper
        self._sample_rate_sps: int = 10

    def __enter__(self) -> NAU7802Chip:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def _poll_until(
        self,
        check: Callable[[], _T | None],
        *,
        timeout_s: float,
        poll_interval_s: float,
        timeout_message: str,
    ) -> _T:
        deadline = self._clock() + max(0.0, timeout_s)
        while True:
            result = check()
            if result is not None:
                return result
            if self._clock() >= deadline:
                raise NAU7802TimeoutError(timeout_message)
            if poll_interval_s > 0:
                self._sleep(poll_interval_s)

    def _ensure_bus(self) -> SMBusProtocol:
        if self._bus is None:
            try:
                self._bus = self._bus_factory(self.bus_number)
                self._owns_bus = True
            except OSError as exc:
                raise NAU7802IOError(f"Failed to open I2C bus {self.bus_number}: {exc}") from exc
        return self._bus

    def _read_reg(self, register: int) -> int:
        bus = self._ensure_bus()
        try:
            with self._lock:
                value = bus.read_byte_data(self.address, register)
        except OSError as exc:
            raise NAU7802IOError(
                f"I2C read failed at addr=0x{self.address:02x} reg=0x{register:02x}: {exc}"
            ) from exc
        return int(value) & 0xFF

    def _write_reg(self, register: int, value: int) -> None:
        bus = self._ensure_bus()
        byte_val = int(value) & 0xFF
        try:
            with self._lock:
                bus.write_byte_data(self.address, register, byte_val)
        except OSError as exc:
            raise NAU7802IOError(
                f"I2C write failed at addr=0x{self.address:02x} "
                f"reg=0x{register:02x} val=0x{byte_val:02x}: {exc}"
            ) from exc

    def _modify_reg(self, register: int, clear_mask: int, set_bits: int) -> int:
        bus = self._ensure_bus()
        try:
            with self._lock:
                current = int(bus.read_byte_data(self.address, register)) & 0xFF
                updated = (current & (~clear_mask & 0xFF)) | (set_bits & 0xFF)
                bus.write_byte_data(self.address, register, updated)
        except OSError as exc:
            raise NAU7802IOError(
                f"I2C RMW failed at addr=0x{self.address:02x} reg=0x{register:02x}: {exc}"
            ) from exc
        return updated

    def _set_bit(self, register: int, bit: int) -> None:
        self._modify_reg(register, 0, 1 << bit)

    def _clear_bit(self, register: int, bit: int) -> None:
        self._modify_reg(register, 1 << bit, 0)

    def _get_bit(self, register: int, bit: int) -> bool:
        return bool(self._read_reg(register) & (1 << bit))

    def is_connected(self) -> bool:
        """Return True if the NAU7802 ACKs at its I2C address."""
        bus = self._ensure_bus()
        for _ in range(2):
            try:
                with self._lock:
                    bus.read_byte(self.address)
                return True
            except OSError:
                continue
        return False

    def get_revision_code(self) -> int:
        """Read the lower 4 bits of DEVICE_REV (0x0F on standard silicon)."""
        return self._read_reg(REG_DEVICE_REV) & 0x0F

    def reset(self) -> None:
        """Pulse PU_CTRL.RR to reset all registers to power-on defaults."""
        self._set_bit(REG_PU_CTRL, BIT_PU_CTRL_RR)
        self._sleep(0.001)
        self._clear_bit(REG_PU_CTRL, BIT_PU_CTRL_RR)

    def power_up(self, *, timeout_s: float = 0.1) -> None:
        """Power up digital and analog domains and wait for PUR."""
        self._modify_reg(
            REG_PU_CTRL,
            0,
            (1 << BIT_PU_CTRL_PUD) | (1 << BIT_PU_CTRL_PUA),
        )
        self._poll_until(
            lambda: True if self._get_bit(REG_PU_CTRL, BIT_PU_CTRL_PUR) else None,
            timeout_s=timeout_s,
            poll_interval_s=0.001,
            timeout_message="Timed out waiting for NAU7802 power-up (PUR)",
        )

    def power_down(self) -> None:
        """Clear PUD and PUA to enter low-power standby."""
        self._modify_reg(
            REG_PU_CTRL,
            (1 << BIT_PU_CTRL_PUD) | (1 << BIT_PU_CTRL_PUA),
            0,
        )

    def set_ldo(self, ldo_volts: float) -> None:
        """Configure internal LDO output voltage and enable AVDDS."""
        rounded = validate_ldo_volts(ldo_volts)
        bits = LDO_VOLTS_TO_BITS[rounded] << 3
        self._modify_reg(REG_CTRL1, 0b00111000, bits)
        self._set_bit(REG_PU_CTRL, BIT_PU_CTRL_AVDDS)

    def set_gain(self, gain: int) -> None:
        """Configure PGA gain (1, 2, 4, 8, 16, 32, 64, or 128)."""
        validated = validate_gain(gain)
        self._modify_reg(REG_CTRL1, 0b00000111, GAIN_TO_BITS[validated])

    def set_sample_rate(self, sample_rate_sps: int) -> None:
        """Configure ADC conversion rate (10, 20, 40, 80, or 320 SPS)."""
        validated = validate_sample_rate(sample_rate_sps)
        self._modify_reg(REG_CTRL2, 0b01110000, SPS_TO_BITS[validated] << 4)
        self._sample_rate_sps = validated

    def set_channel(self, channel: int) -> None:
        """Select differential input channel 1 or 2."""
        validated = validate_channel(channel)
        if validated == 1:
            self._clear_bit(REG_CTRL2, BIT_CTRL2_CHS)
        else:
            self._set_bit(REG_CTRL2, BIT_CTRL2_CHS)

    def calibrate_afe(
        self,
        mode: CalibrationMode = CalibrationMode.INTERNAL,
        *,
        timeout_s: float = 1.0,
    ) -> None:
        """Run on-chip AFE calibration and verify CAL_ERROR == 0."""
        cal_mode = CalibrationMode(mode)
        calmod_bits = int(cal_mode) & 0b11
        self._modify_reg(
            REG_CTRL2,
            0b00000011,
            calmod_bits | (1 << BIT_CTRL2_CALS),
        )

        def _check_done() -> int | None:
            ctrl2 = self._read_reg(REG_CTRL2)
            return None if (ctrl2 & (1 << BIT_CTRL2_CALS)) else ctrl2

        ctrl2 = self._poll_until(
            _check_done,
            timeout_s=timeout_s,
            poll_interval_s=0.005,
            timeout_message=(
                f"Timed out waiting for NAU7802 AFE calibration (mode={cal_mode.name})"
            ),
        )
        if ctrl2 & (1 << BIT_CTRL2_CAL_ERROR):
            raise NAU7802CalibrationError(f"NAU7802 AFE calibration failed (mode={cal_mode.name})")

    def calibrate_internal(
        self,
        *,
        timeout_s: float = 1.0,
        flush_samples: int = DEFAULT_INIT_FLUSH_SAMPLES,
        sample_timeout_s: float | None = None,
    ) -> None:
        """Run safe internal PGA offset calibration (ignores external load) and flush."""
        self.calibrate_afe(CalibrationMode.INTERNAL, timeout_s=timeout_s)
        if flush_samples > 0:
            self.flush_readings(count=flush_samples, timeout_per_sample_s=sample_timeout_s)

    def initialize(
        self,
        *,
        gain: int = 64,
        ldo_volts: float = 3.0,
        sample_rate_sps: int = 10,
        channel: int = 1,
        flush_samples: int = DEFAULT_INIT_FLUSH_SAMPLES,
        ldo_settle_s: float = DEFAULT_LDO_SETTLE_S,
    ) -> int:
        """Execute full datasheet §9.1/§9.14 power-on sequence.

        Returns the chip revision code (typically ``0x0F``).
        """
        # Validate parameters before touching hardware registers.
        gain = validate_gain(gain)
        ldo_volts = validate_ldo_volts(ldo_volts)
        sample_rate_sps = validate_sample_rate(sample_rate_sps)
        channel = validate_channel(channel)

        if not self.is_connected():
            raise NAU7802IOError(
                f"NAU7802 did not ACK on bus {self.bus_number} at 0x{self.address:02x}"
            )

        self.reset()
        self.power_up()
        self.set_ldo(ldo_volts)
        self.set_gain(gain)
        self.set_sample_rate(sample_rate_sps)
        self.set_channel(channel)
        self._write_reg(REG_ADC, ADC_CHOPPER_DISABLED)
        self._set_bit(REG_PGA_PWR, BIT_PGA_PWR_CAP_EN)
        if ldo_settle_s > 0:
            self._sleep(ldo_settle_s)

        revision = self.get_revision_code()
        self.calibrate_internal(timeout_s=1.0, flush_samples=flush_samples)
        return revision

    def data_ready(self) -> bool:
        """Return True when Cycle Ready (PU_CTRL.CR) indicates a fresh conversion."""
        return self._get_bit(REG_PU_CTRL, BIT_PU_CTRL_CR)

    def read_raw(self, *, check_saturation: bool = True) -> int:
        """Read the signed 24-bit ADC conversion register (ADCO_B2..B0)."""
        bus = self._ensure_bus()
        try:
            with self._lock:
                raw_bytes = bus.read_i2c_block_data(self.address, REG_ADCO_B2, 3)
        except OSError as exc:
            raise NAU7802IOError(
                f"I2C block read failed at addr=0x{self.address:02x}: {exc}"
            ) from exc

        if len(raw_bytes) != 3:
            raise NAU7802IOError(f"Expected 3 ADC bytes from NAU7802, received {len(raw_bytes)}")

        value = int.from_bytes(bytes(b & 0xFF for b in raw_bytes), byteorder="big", signed=True)
        if check_saturation and abs(value) >= ADC_SATURATION_ABS:
            raise NAU7802SaturationError(
                f"NAU7802 ADC reading saturated at {value} (check bridge wiring or gain)"
            )
        return value

    def wait_and_read(
        self,
        *,
        timeout_s: float | None = None,
        poll_interval_s: float | None = None,
        check_saturation: bool = True,
    ) -> int:
        """Wait for Cycle Ready with a bounded deadline, then return one 24-bit sample."""
        effective_timeout = (
            sample_timeout_for_sps(self._sample_rate_sps) if timeout_s is None else timeout_s
        )
        effective_poll = (
            poll_interval_for_sps(self._sample_rate_sps)
            if poll_interval_s is None
            else poll_interval_s
        )
        self._poll_until(
            lambda: True if self.data_ready() else None,
            timeout_s=effective_timeout,
            poll_interval_s=effective_poll,
            timeout_message=(
                f"Timed out after {effective_timeout:.3f}s waiting for NAU7802 conversion"
            ),
        )
        return self.read_raw(check_saturation=check_saturation)

    def flush_readings(self, *, count: int = 5, timeout_per_sample_s: float | None = None) -> None:
        """Discard ``count`` fresh conversions after reset/config/calibration."""
        for _ in range(max(0, count)):
            self.wait_and_read(timeout_s=timeout_per_sample_s, check_saturation=False)

    def close(self) -> None:
        """Power down best-effort and close the underlying SMBus if owned."""
        bus = self._bus
        if bus is None:
            return
        try:
            with suppress(NAU7802Error, OSError):
                self.power_down()
        finally:
            self._bus = None
            if self._owns_bus:
                with suppress(OSError):
                    bus.close()
