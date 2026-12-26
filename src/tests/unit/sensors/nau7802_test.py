"""Workstation unit tests for the first-party NAU7802 driver, calibration store, and bench CLI."""

from __future__ import annotations

import io
import json
import pickle
import threading
import time
from collections import deque
from pathlib import Path
from unittest.mock import patch

import pytest

import tools.calibrate_load_cell as calibrate_load_cell
from drivers.sensors.NAU7802 import (
    ACTIVE_LOOP_TIME_S,
    DEFAULT_MIN_SETTLE_SAMPLES,
    DEFAULT_SETTLE_STDDEV_G,
    DEFAULT_WINDOW_SIZE,
    IDLE_LOOP_TIME_S,
    NAU7802,
    ScaleFilter,
)
from drivers.sensors.nau7802_chip import (
    ADC_CHOPPER_DISABLED,
    BIT_CTRL2_CAL_ERROR,
    BIT_CTRL2_CALS,
    BIT_PGA_PWR_CAP_EN,
    BIT_PU_CTRL_AVDDS,
    BIT_PU_CTRL_CR,
    BIT_PU_CTRL_PUA,
    BIT_PU_CTRL_PUD,
    BIT_PU_CTRL_PUR,
    BIT_PU_CTRL_RR,
    DEFAULT_INIT_FLUSH_SAMPLES,
    DEFAULT_LDO_SETTLE_S,
    DEVICE_ADDRESS,
    EXPECTED_REVISION_CODE,
    MIN_SAMPLE_TIMEOUT_S,
    REG_ADC,
    REG_ADCO_B2,
    REG_CTRL1,
    REG_CTRL2,
    REG_DEVICE_REV,
    REG_PGA_PWR,
    REG_PU_CTRL,
    CalibrationMode,
    NAU7802CalibrationError,
    NAU7802Chip,
    NAU7802IOError,
    NAU7802SaturationError,
    NAU7802TimeoutError,
)
from helpers.i2c_lock import I2CBusLock
from helpers.nau7802_calibration import (
    ENV_CALIBRATION_FACTOR,
    ENV_GAIN,
    ENV_ZERO_OFFSET,
    LEGACY_FALLBACK_GAIN,
    NAU7802Calibration,
    calibration_file_path,
    load_calibration_file,
    resolve_calibration,
    sample_settled_window,
    save_calibration,
    update_zero_offset,
)
from tests.unit.common.recording_lock import RecordingLock
from tools.calibrate_load_cell import (
    expected_counts_per_gram,
    format_balena_backup_env,
    run_bench_calibration,
)


def _encode_signed_24(value: int) -> list[int]:
    return list(int(value).to_bytes(3, byteorder="big", signed=True))


class FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += max(0.0, seconds)


class FakeSMBus:
    """In-memory NAU7802 I2C register & conversion simulator."""

    def __init__(
        self,
        readings: list[int] | None = None,
        *,
        revision: int = EXPECTED_REVISION_CODE,
        ack: bool = True,
        pur_ready_after: int = 0,
        cal_ready_after: int = 0,
        cal_error: bool = False,
        cr_ready_pattern: list[bool] | None = None,
    ) -> None:
        self.regs: dict[int, int] = {
            REG_PU_CTRL: 0x00,
            REG_CTRL1: 0x00,
            REG_CTRL2: 0x00,
            REG_ADC: 0x00,
            REG_PGA_PWR: 0x00,
            REG_DEVICE_REV: revision,
        }
        self.ack = ack
        self.fail_on_read = False
        self.fail_on_write = False
        self.fail_on_block_read = False
        self.pur_ready_after = pur_ready_after
        self.cal_ready_after = cal_ready_after
        self.cal_error = cal_error
        self._pur_polls = 0
        self._cal_polls = 0
        self._cr_pattern = deque(cr_ready_pattern or [])
        self._readings = deque(readings if readings is not None else [1000] * 64)
        self.writes: list[tuple[int, int]] = []
        self.cal_modes_triggered: list[int] = []
        self.closed = False

    def read_byte(self, i2c_addr: int, force: bool | None = None) -> int:
        if i2c_addr != DEVICE_ADDRESS or not self.ack:
            raise OSError("NACK")
        return 0

    def read_byte_data(self, i2c_addr: int, register: int, force: bool | None = None) -> int:
        if i2c_addr != DEVICE_ADDRESS or self.fail_on_read:
            raise OSError("I2C read NACK")
        val = self.regs.get(register, 0)
        if register == REG_PU_CTRL:
            if val & (1 << BIT_PU_CTRL_PUD) and val & (1 << BIT_PU_CTRL_PUA):
                if self._pur_polls >= self.pur_ready_after:
                    val |= 1 << BIT_PU_CTRL_PUR
                else:
                    val &= ~(1 << BIT_PU_CTRL_PUR)
                self._pur_polls += 1
            ready = self._cr_pattern.popleft() if self._cr_pattern else True
            if ready:
                val |= 1 << BIT_PU_CTRL_CR
            else:
                val &= ~(1 << BIT_PU_CTRL_CR)
        elif register == REG_CTRL2 and (val & (1 << BIT_CTRL2_CALS)):
            if self._cal_polls >= self.cal_ready_after:
                val &= ~(1 << BIT_CTRL2_CALS)
                if self.cal_error:
                    val |= 1 << BIT_CTRL2_CAL_ERROR
                else:
                    val &= ~(1 << BIT_CTRL2_CAL_ERROR)
                self.regs[REG_CTRL2] = val
            self._cal_polls += 1
        return val

    def write_byte_data(
        self, i2c_addr: int, register: int, value: int, force: bool | None = None
    ) -> None:
        if i2c_addr != DEVICE_ADDRESS or self.fail_on_write:
            raise OSError("I2C write NACK")
        self.writes.append((register, value & 0xFF))
        self.regs[register] = value & 0xFF
        if register == REG_CTRL2 and (value & (1 << BIT_CTRL2_CALS)):
            self._cal_polls = 0
            self.cal_modes_triggered.append(value & 0b11)

    def read_i2c_block_data(
        self, i2c_addr: int, register: int, length: int, force: bool | None = None
    ) -> list[int]:
        if i2c_addr != DEVICE_ADDRESS or self.fail_on_block_read:
            raise OSError("I2C block read NACK")
        assert register == REG_ADCO_B2
        assert length == 3
        reading = self._readings.popleft() if len(self._readings) > 1 else self._readings[0]
        return _encode_signed_24(reading)

    def close(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# NAU7802Chip register & protocol tests
# ---------------------------------------------------------------------------


def test_chip_constructor_has_no_hardware_side_effects():
    called = False

    def exploding_factory(bus_num: int):
        nonlocal called
        called = True
        raise AssertionError("bus_factory should not run during __init__")

    chip = NAU7802Chip(bus_factory=exploding_factory)
    assert called is False
    chip.close()
    assert called is False


def test_chip_initialize_writes_datasheet_registers_and_flushes():
    clock = FakeClock()
    lock = RecordingLock()
    bus = FakeSMBus(readings=[10, 20, 30, 40, 50, 99999])
    chip = NAU7802Chip(bus=bus, lock=lock, clock=clock.monotonic, sleeper=clock.sleep)

    rev = chip.initialize(gain=64, ldo_volts=3.0, sample_rate_sps=10, flush_samples=5)

    assert rev == EXPECTED_REVISION_CODE
    # CTRL1: VLDO 3.0V = 0b101 << 3 (0x28), GAIN 64 = 0b110 (0x06) -> 0x2E
    assert bus.regs[REG_CTRL1] == 0x2E
    # PU_CTRL: PUD | PUA | AVDDS set, RR cleared
    assert bus.regs[REG_PU_CTRL] & (1 << BIT_PU_CTRL_PUD)
    assert bus.regs[REG_PU_CTRL] & (1 << BIT_PU_CTRL_PUA)
    assert bus.regs[REG_PU_CTRL] & (1 << BIT_PU_CTRL_AVDDS)
    assert not (bus.regs[REG_PU_CTRL] & (1 << BIT_PU_CTRL_RR))
    # CTRL2: 10 SPS (0b000 << 4), channel 1 (CHS=0), internal calibration triggered
    assert (bus.regs[REG_CTRL2] & 0b11110000) == 0x00
    assert bus.cal_modes_triggered == [int(CalibrationMode.INTERNAL)]
    # Datasheet §9.1 & §9.14 settings
    assert bus.regs[REG_ADC] == ADC_CHOPPER_DISABLED
    assert bus.regs[REG_PGA_PWR] & (1 << BIT_PGA_PWR_CAP_EN)
    # 5 readings flushed, next reading is 99999
    assert chip.read_raw() == 99999
    assert lock.entered == lock.exited
    assert lock.entered > 0
    assert not lock.held


def test_chip_decodes_signed_24bit_and_detects_rail_saturation():
    bus = FakeSMBus(readings=[0, -2, 123456, -123456, 8_388_607, -8_388_608])
    chip = NAU7802Chip(bus=bus)

    assert chip.read_raw() == 0
    assert chip.read_raw() == -2
    assert chip.read_raw() == 123456
    assert chip.read_raw() == -123456
    with pytest.raises(NAU7802SaturationError):
        chip.read_raw()
    with pytest.raises(NAU7802SaturationError):
        chip.read_raw()


def test_chip_raises_on_i2c_errors_instead_of_returning_zero_or_true():
    clock = FakeClock()
    bus = FakeSMBus(ack=False)
    chip = NAU7802Chip(bus=bus, clock=clock.monotonic, sleeper=clock.sleep)

    with pytest.raises(NAU7802IOError):
        chip.initialize()

    bus.ack = True
    bus.fail_on_read = True
    with pytest.raises(NAU7802IOError):
        chip.data_ready()

    bus.fail_on_read = False
    bus.fail_on_block_read = True
    with pytest.raises(NAU7802IOError):
        chip.read_raw()


def test_chip_raises_on_timeouts_and_calibration_error():
    clock = FakeClock()
    # PUR timeout
    bus_pur = FakeSMBus(pur_ready_after=9999)
    chip_pur = NAU7802Chip(bus=bus_pur, clock=clock.monotonic, sleeper=clock.sleep)
    with pytest.raises(NAU7802TimeoutError, match="PUR"):
        chip_pur.power_up(timeout_s=0.01)

    # CAL_ERROR bit set
    bus_cal = FakeSMBus(cal_error=True)
    chip_cal = NAU7802Chip(bus=bus_cal, clock=clock.monotonic, sleeper=clock.sleep)
    with pytest.raises(NAU7802CalibrationError):
        chip_cal.calibrate_afe(CalibrationMode.INTERNAL)

    # CR polling timeout releases lock between polls
    lock = RecordingLock()
    sleep_lock_states: list[bool] = []

    def tracking_sleep(dt: float) -> None:
        sleep_lock_states.append(lock.held)
        clock.sleep(dt)

    bus_cr = FakeSMBus(cr_ready_pattern=[False] * 50)
    chip_cr = NAU7802Chip(bus=bus_cr, lock=lock, clock=clock.monotonic, sleeper=tracking_sleep)
    with pytest.raises(NAU7802TimeoutError, match="conversion"):
        chip_cr.wait_and_read(timeout_s=0.05, poll_interval_s=0.01)
    assert sleep_lock_states
    assert all(held is False for held in sleep_lock_states)


def test_chip_close_powers_down_and_closes_only_owned_bus():
    owned_bus = FakeSMBus()
    chip_owned = NAU7802Chip(bus_factory=lambda _: owned_bus)
    chip_owned.power_up()
    chip_owned.close()
    assert owned_bus.closed is True
    assert not (owned_bus.regs[REG_PU_CTRL] & ((1 << BIT_PU_CTRL_PUD) | (1 << BIT_PU_CTRL_PUA)))

    external_bus = FakeSMBus()
    chip_ext = NAU7802Chip(bus=external_bus)
    chip_ext.power_up()
    chip_ext.close()
    assert external_bus.closed is False


def test_i2c_bus_lock_context_manager(tmp_path):
    lock_path = tmp_path / "i2c1.lock"
    lock = I2CBusLock(str(lock_path))
    with lock:
        assert lock_path.exists()


def test_i2c_bus_lock_pickle_roundtrip(tmp_path):
    lock_path = tmp_path / "i2c1.lock"
    lock = I2CBusLock(str(lock_path))
    restored = pickle.loads(pickle.dumps(lock))
    assert restored.lock_path == str(lock_path)
    with restored:
        assert lock_path.exists()


def test_i2c_bus_lock_serializes_threads_and_releases_on_errors(tmp_path):
    lock_path = tmp_path / "contention.lock"
    lock = I2CBusLock(str(lock_path))

    # Exception inside the context releases both thread lock and flock.
    with pytest.raises(RuntimeError, match="boom"), lock:
        raise RuntimeError("boom")

    # Interrupted flock (BaseException) releases the thread lock so later acquires succeed.
    with (
        patch("helpers.i2c_lock.fcntl.flock", side_effect=KeyboardInterrupt),
        pytest.raises(KeyboardInterrupt),
        lock,
    ):
        pass

    # Two threads contending on the same lock cannot overlap.
    events: list[str] = []
    entered_first = threading.Event()
    entered_second = threading.Event()

    def worker() -> None:
        with lock:
            events.append("worker_enter")
            entered_second.set()

    with lock:
        events.append("main_enter")
        entered_first.set()
        thread = threading.Thread(target=worker)
        thread.start()
        assert not entered_second.wait(0.05)
        time.sleep(0.01)
        events.append("main_exit")

    thread.join(timeout=1.0)
    assert events == ["main_enter", "main_exit", "worker_enter"]


# ---------------------------------------------------------------------------
# Calibration persistence & resolution tests
# ---------------------------------------------------------------------------


def test_calibration_atomic_save_and_load_roundtrip(tmp_path):
    cal = NAU7802Calibration(
        calibration_factor=168.73,
        zero_offset=124830.5,
        gain=64,
        ldo_volts=3.0,
        sample_rate_sps=10,
        calibration_mass_g=2000.0,
        calibrated_at_utc="2026-12-10T20:00:00Z",
        source="bench_two_point",
    )
    saved = Path(save_calibration(cal, data_dir=str(tmp_path)))
    assert saved == Path(calibration_file_path(str(tmp_path)))
    assert saved.is_file()
    # Ensure no lingering temp files
    assert [p.name for p in saved.parent.iterdir()] == ["nau7802.json"]

    loaded = load_calibration_file(str(tmp_path))
    assert loaded == cal
    assert loaded.is_zero_calibrated is True
    assert loaded.raw_to_grams(124830.5 + 168.73 * 500.0) == pytest.approx(500.0)


def test_calibration_validation_rejects_zero_factor_and_missing_gain(tmp_path):
    with pytest.raises(ValueError, match="non-zero"):
        NAU7802Calibration(calibration_factor=0.0, zero_offset=0.0, gain=64)

    with pytest.raises(ValueError, match="Unsupported NAU7802 gain"):
        NAU7802Calibration(calibration_factor=42.0, zero_offset=0.0, gain=99)

    cal_path = Path(calibration_file_path(str(tmp_path)))
    cal_path.parent.mkdir(parents=True)
    cal_path.write_text(
        json.dumps({"calibration_factor": 168.0, "zero_offset": 100.0}),
        encoding="utf-8",
    )
    assert load_calibration_file(str(tmp_path)) is None


def test_calibration_resolution_precedence_file_env_fallback(tmp_path):
    fallback_json = tmp_path / "CalibrationDetails.json"
    fallback_json.write_text(json.dumps({"NAU7802_CALIBRATION_FACTOR": 42.1825}), encoding="utf-8")

    # 3. Fallback when neither file nor env exists -> uses legacy GAIN_16
    cal_fallback = resolve_calibration(
        data_dir=str(tmp_path),
        fallback_file=str(fallback_json),
        environ={},
    )
    assert cal_fallback.source == "fallback"
    assert cal_fallback.calibration_factor == pytest.approx(42.1825)
    assert cal_fallback.gain == LEGACY_FALLBACK_GAIN
    assert cal_fallback.is_zero_calibrated is False

    # 2. OpenBalena env vars beat fallback and persist a local recovery copy
    env = {
        ENV_CALIBRATION_FACTOR: "170.5",
        ENV_ZERO_OFFSET: "50000",
        ENV_GAIN: "64",
    }
    cal_env = resolve_calibration(
        data_dir=str(tmp_path),
        fallback_file=str(fallback_json),
        environ=env,
    )
    assert cal_env.source == "env"
    assert cal_env.calibration_factor == pytest.approx(170.5)
    assert cal_env.zero_offset == pytest.approx(50000.0)
    assert cal_env.gain == 64
    assert load_calibration_file(str(tmp_path)) == cal_env

    # 1. Persisted file takes precedence over env vars
    file_cal = NAU7802Calibration(
        calibration_factor=165.0, zero_offset=51000.0, gain=64, source="bench_two_point"
    )
    save_calibration(file_cal, data_dir=str(tmp_path))
    cal_file = resolve_calibration(
        data_dir=str(tmp_path),
        fallback_file=str(fallback_json),
        environ=env,
    )
    assert cal_file == file_cal


def test_update_zero_offset_preserves_span_and_gain(tmp_path):
    original = NAU7802Calibration(
        calibration_factor=168.73,
        zero_offset=10000.0,
        gain=64,
        calibration_mass_g=2000.0,
        source="bench_two_point",
    )
    save_calibration(original, data_dir=str(tmp_path))

    updated = update_zero_offset(original, 10250.0, data_dir=str(tmp_path))
    assert updated.zero_offset == pytest.approx(10250.0)
    assert updated.calibration_factor == pytest.approx(168.73)
    assert updated.gain == 64
    assert updated.tared_at_utc is not None
    assert load_calibration_file(str(tmp_path)) == updated


# ---------------------------------------------------------------------------
# ScaleFilter & NAU7802 DriverBase tests
# ---------------------------------------------------------------------------


def test_scale_filter_trimmed_mean_rejects_mechanical_spikes():
    filt = ScaleFilter(window_size=10, min_settle_samples=5, trim_fraction=0.2)
    samples = [1000, 1001, 999, 1000, 50000, 1000, -40000, 1002, 998, 1000]
    for s in samples:
        filt.add(s)

    # Top 2 and bottom 2 dropped (50000, 1002, -40000, 998)
    assert filt.trimmed_mean() == pytest.approx(1000.0)
    assert filt.has_settle_window is True


def test_driver_preserves_loaded_weight_on_boot_and_ignores_transient_errors(tmp_path):
    cal = NAU7802Calibration(
        calibration_factor=100.0,
        zero_offset=50000.0,
        gain=64,
        ldo_volts=3.0,
        sample_rate_sps=10,
        source="bench_two_point",
    )
    save_calibration(cal, data_dir=str(tmp_path))

    # 1250g compost sitting in the bin during reboot -> raw = 50000 + 1250*100 = 175000
    clock = FakeClock()
    bus = FakeSMBus(readings=[175000] * 40)
    driver = NAU7802(
        data_dir=str(tmp_path),
        chip_factory=lambda **kw: NAU7802Chip(bus=bus, **kw),
        i2c_lock=RecordingLock(),
        window_size=10,
        min_settle_samples=5,
        seed_samples=5,
        max_consecutive_errors=3,
        clock=clock.monotonic,
        sleeper=clock.sleep,
    )
    driver.testing = True
    driver.createDataDict()

    assert driver.initialize() is True
    assert driver.data["initialized"].value == 1
    assert driver.data["healthy"].value == 1
    assert driver.data["weight"].value == pytest.approx(1250.0)
    assert driver.data["settled"].value == 1

    # Transient I2C failure must NOT emit phantom (0 - 50000)/100 = -500g weight!
    bus.fail_on_block_read = True
    driver.measure()
    assert driver.data["weight"].value == pytest.approx(1250.0)
    assert driver.data["settled"].value == 0
    assert driver.data["healthy"].value == 1

    # 3 consecutive failures mark unhealthy (still no phantom weight!)
    driver.measure()
    driver.measure()
    assert driver.data["weight"].value == pytest.approx(1250.0)
    assert driver.data["healthy"].value == 0

    driver.kill()
    assert driver.data["initialized"].value == 0


def test_driver_explicit_tare_and_safe_internal_recal(tmp_path):
    cal = NAU7802Calibration(
        calibration_factor=100.0,
        zero_offset=50000.0,
        gain=64,
        source="bench_two_point",
    )
    save_calibration(cal, data_dir=str(tmp_path))

    clock = FakeClock()
    bus = FakeSMBus(readings=[60000] * 80)  # 100 g initially
    driver = NAU7802(
        data_dir=str(tmp_path),
        chip_factory=lambda **kw: NAU7802Chip(bus=bus, **kw),
        i2c_lock=RecordingLock(),
        seed_samples=5,
        tare_samples=10,
        clock=clock.monotonic,
        sleeper=clock.sleep,
    )
    driver.testing = True
    driver.createDataDict()
    assert driver.initialize() is True
    assert driver.data["weight"].value == pytest.approx(100.0)

    # Safe internal AFE recalibration preserves the 100g reading and zero_offset
    driver.getEvent("RECALIBRATE_INTERNAL").set()
    driver.measure()
    assert not driver.getEvent("RECALIBRATE_INTERNAL").is_set()
    assert driver.data["weight"].value == pytest.approx(100.0)
    assert driver.calibration is not None
    assert driver.calibration.zero_offset == pytest.approx(50000.0)

    # Explicit empty-bin TARE updates zero_offset to 60000, persists, and zeroes weight immediately
    driver.getEvent("TARE").set()
    driver.measure()
    assert not driver.getEvent("TARE").is_set()
    assert driver.data["weight"].value == pytest.approx(0.0)
    assert driver.data["settled"].value == 1
    # Subsequent empty reading must keep settled=1 instead of flipping back to 0.
    driver.measure()
    assert driver.data["weight"].value == pytest.approx(0.0)
    assert driver.data["settled"].value == 1
    persisted = load_calibration_file(str(tmp_path))
    assert persisted is not None
    assert persisted.zero_offset == pytest.approx(60000.0)
    assert persisted.calibration_factor == pytest.approx(100.0)


# ---------------------------------------------------------------------------
# Guided bench calibration CLI tests
# ---------------------------------------------------------------------------


def test_bench_calibration_two_point_workflow_and_qc_csv(tmp_path):
    # Theoretical 20kg, 2.0 mV/V cell at GAIN_64 -> 107.374 counts/g
    expected = expected_counts_per_gram(capacity_g=20000.0, mv_per_v=2.0, gain=64)
    zero_raw = 50_000
    loaded_raw = round(zero_raw + expected * 2000.0)
    verify_raw = round(zero_raw + expected * 1000.0)

    # 10 init flush + (5 flush + 10 zero) + (5 flush + 10 loaded) + (5 flush + 10 rtz) + (5 flush + 10 verify)
    readings = (
        [zero_raw] * 10
        + [zero_raw] * 5
        + [zero_raw] * 10
        + [loaded_raw] * 5
        + [loaded_raw] * 10
        + [zero_raw + 50] * 5
        + [zero_raw + 50] * 10  # ~0.47 g return-to-zero error (< 3 g limit)
        + [verify_raw] * 5
        + [verify_raw] * 10
    )
    clock = FakeClock()
    bus = FakeSMBus(readings=readings)
    chip = NAU7802Chip(bus=bus, clock=clock.monotonic, sleeper=clock.sleep)
    qc_csv = tmp_path / "qc.csv"
    out = io.StringIO()

    result = run_bench_calibration(
        chip,
        data_dir=str(tmp_path / "data"),
        mass_g=2000.0,
        gain=64,
        ldo_volts=3.0,
        sample_rate_sps=10,
        sample_count=10,
        verify_mass_g=1000.0,
        expected_capacity_g=20000.0,
        expected_mv_per_v=2.0,
        qc_csv=str(qc_csv),
        bin_label="fixture-bin-01",
        prompt_fn=lambda _: "",
        output=out,
    )

    assert result.calibration.calibration_factor == pytest.approx(expected, rel=1e-3)
    assert result.calibration.zero_offset == pytest.approx(zero_raw)
    assert result.return_to_zero_error_g == pytest.approx(50.0 / expected, abs=0.05)
    assert result.verify_error_g == pytest.approx(0.0, abs=0.2)
    assert load_calibration_file(str(tmp_path / "data")) == result.calibration
    assert "NAU7802_CALIBRATION_FACTOR=" in format_balena_backup_env(result.calibration)
    assert qc_csv.is_file()
    assert "fixture-bin-01" in qc_csv.read_text(encoding="utf-8")


def test_bench_calibration_rejects_small_mass_reversed_wiring_and_rtz_drift(tmp_path):
    clock = FakeClock()
    bus = FakeSMBus(readings=[50_000] * 40)
    chip = NAU7802Chip(bus=bus, clock=clock.monotonic, sleeper=clock.sleep)

    # Small mass rejected by default
    with pytest.raises(ValueError, match="recommended minimum"):
        run_bench_calibration(chip, data_dir=str(tmp_path), mass_g=100.0, prompt_fn=lambda _: "")

    # Reversed wiring (loaded < zero) rejected
    bus_rev = FakeSMBus(readings=[50_000] * 10 + [50_000] * 15 + [10_000] * 15)
    chip_rev = NAU7802Chip(bus=bus_rev, clock=clock.monotonic, sleeper=clock.sleep)
    with pytest.raises(ValueError, match="Non-positive span delta"):
        run_bench_calibration(
            chip_rev,
            data_dir=str(tmp_path),
            mass_g=2000.0,
            sample_count=10,
            prompt_fn=lambda _: "",
            output=io.StringIO(),
        )

    # Excessive return-to-zero drift (> 3g) rejected before saving
    bus_drift = FakeSMBus(readings=[50_000] * 10 + [50_000] * 15 + [250_000] * 15 + [51_000] * 15)
    chip_drift = NAU7802Chip(bus=bus_drift, clock=clock.monotonic, sleeper=clock.sleep)
    with pytest.raises(ValueError, match="Return-to-zero error"):
        run_bench_calibration(
            chip_drift,
            data_dir=str(tmp_path / "drift"),
            mass_g=2000.0,
            sample_count=10,
            prompt_fn=lambda _: "",
            output=io.StringIO(),
        )
    assert load_calibration_file(str(tmp_path / "drift")) is None


def test_bench_calibration_tare_only_preserves_span_factor(tmp_path):
    data_dir = str(tmp_path / "data")
    existing = NAU7802Calibration(
        calibration_factor=168.73,
        zero_offset=50_000.0,
        gain=64,
        source="bench_two_point",
    )
    save_calibration(existing, data_dir=data_dir)

    clock = FakeClock()
    bus = FakeSMBus(readings=[52_000] * 20)
    chip = NAU7802Chip(bus=bus, clock=clock.monotonic, sleeper=clock.sleep)

    result = run_bench_calibration(
        chip,
        data_dir=data_dir,
        tare_only=True,
        sample_count=10,
        prompt_fn=lambda _: "",
        output=io.StringIO(),
    )

    assert result.calibration.zero_offset == pytest.approx(52_000.0)
    assert result.calibration.calibration_factor == pytest.approx(168.73)
    assert result.calibration.gain == 64


def test_bench_calibration_rtz_waits_for_oscillation_to_settle(tmp_path):
    zero_raw = 50_000
    loaded_raw = 250_000  # 1000 g -> 200 counts/g
    # 10 init flush + 5/10 zero + 5/10 loaded + 5 flush + 10 oscillating RTZ + 10 settled near zero
    oscillating_rtz = [
        zero_raw + 4000,
        zero_raw - 3500,
        zero_raw + 3000,
        zero_raw - 2500,
        zero_raw + 2000,
        zero_raw - 1500,
        zero_raw + 1200,
        zero_raw - 900,
        zero_raw + 700,
        zero_raw - 600,
    ]
    settled_rtz = [zero_raw + 50] * 10  # +0.25 g
    readings = (
        [zero_raw] * 10
        + [zero_raw] * 15
        + [loaded_raw] * 15
        + [loaded_raw] * 5
        + oscillating_rtz
        + settled_rtz
    )
    clock = FakeClock()
    bus = FakeSMBus(readings=readings)
    chip = NAU7802Chip(bus=bus, clock=clock.monotonic, sleeper=clock.sleep)
    out = io.StringIO()

    result = run_bench_calibration(
        chip,
        data_dir=str(tmp_path / "data"),
        mass_g=1000.0,
        gain=64,
        sample_count=10,
        settle_stddev_g=1.0,
        max_settle_s=5.0,
        prompt_fn=lambda _: "",
        output=out,
        clock=clock.monotonic,
    )

    assert result.return_to_zero_error_g == pytest.approx(0.25, abs=0.05)
    assert "WARNING:" not in out.getvalue()
    assert load_calibration_file(str(tmp_path / "data")) == result.calibration


def test_bench_calibration_rtz_warns_on_settle_timeout_and_validates_thresholds(tmp_path):
    zero_raw = 50_000
    loaded_raw = 250_000  # 1000 g -> 200 counts/g
    noisy_rtz = [zero_raw + (1500 if i % 2 == 0 else -1500) for i in range(20)]
    readings = [zero_raw] * 10 + [zero_raw] * 15 + [loaded_raw] * 15 + [loaded_raw] * 5 + noisy_rtz
    clock = FakeClock()
    bus = FakeSMBus(readings=readings)
    chip = NAU7802Chip(bus=bus, clock=clock.monotonic, sleeper=clock.sleep)
    out = io.StringIO()

    result = run_bench_calibration(
        chip,
        data_dir=str(tmp_path / "data"),
        mass_g=1000.0,
        gain=64,
        sample_count=10,
        settle_stddev_g=0.5,
        max_settle_s=0.0,
        prompt_fn=lambda _: "",
        output=out,
        clock=clock.monotonic,
    )
    assert "WARNING: Return-to-zero reading did not settle" in out.getvalue()
    assert result.return_to_zero_error_g == pytest.approx(0.0, abs=0.1)

    with pytest.raises(ValueError, match="max_return_to_zero_g"):
        run_bench_calibration(chip, data_dir=str(tmp_path), max_return_to_zero_g=0.0)
    with pytest.raises(ValueError, match="settle_stddev_g"):
        run_bench_calibration(chip, data_dir=str(tmp_path), settle_stddev_g=-1.0)
    with pytest.raises(ValueError, match="max_settle_s"):
        run_bench_calibration(chip, data_dir=str(tmp_path), max_settle_s=-0.5)
    with pytest.raises(ValueError, match="sample_count"):
        run_bench_calibration(chip, data_dir=str(tmp_path), sample_count=0)
    with pytest.raises(ValueError, match="verify_mass_g"):
        run_bench_calibration(chip, data_dir=str(tmp_path), verify_mass_g=0.0)
    with pytest.raises(ValueError, match="expected_capacity_g and expected_mv_per_v"):
        run_bench_calibration(chip, data_dir=str(tmp_path), expected_capacity_g=20000.0)


def test_driver_recovers_after_initial_init_failure_and_uses_unpaced_loop_time(tmp_path):
    cal = NAU7802Calibration(
        calibration_factor=100.0,
        zero_offset=50_000.0,
        gain=64,
        sample_rate_sps=10,
        source="bench_two_point",
    )
    save_calibration(cal, data_dir=str(tmp_path))

    clock = FakeClock()
    bus = FakeSMBus(readings=[60_000] * 30, ack=False)
    driver = NAU7802(
        data_dir=str(tmp_path),
        chip_factory=lambda **kw: NAU7802Chip(bus=bus, **kw),
        i2c_lock=RecordingLock(),
        seed_samples=3,
        reconnect_backoff_s=5.0,
        clock=clock.monotonic,
        sleeper=clock.sleep,
    )
    driver.testing = True
    driver.createDataDict()

    assert driver.initialize() is False
    assert driver.loopTime == IDLE_LOOP_TIME_S
    assert driver._consecutive_errors == 0

    bus.ack = True
    driver.measure()
    assert driver.initialized is True
    assert driver.loopTime == ACTIVE_LOOP_TIME_S
    assert driver.loopTime < (1.0 / cal.sample_rate_sps)
    assert driver.data["healthy"].value == 1
    assert driver.data["weight"].value == pytest.approx(100.0)


def test_bench_calibration_tare_only_saves_once_and_leaves_rtz_none(tmp_path, monkeypatch):
    data_dir = str(tmp_path / "data")
    existing = NAU7802Calibration(
        calibration_factor=168.73,
        zero_offset=50_000.0,
        gain=64,
        source="bench_two_point",
    )
    save_calibration(existing, data_dir=data_dir)

    save_calls: list[NAU7802Calibration] = []
    real_save = calibrate_load_cell.save_calibration

    def spy_save(cal: NAU7802Calibration, *, data_dir: str = "../data") -> str:
        save_calls.append(cal)
        return real_save(cal, data_dir=data_dir)

    monkeypatch.setattr(calibrate_load_cell, "save_calibration", spy_save)

    clock = FakeClock()
    bus = FakeSMBus(readings=[52_000] * 20)
    chip = NAU7802Chip(bus=bus, clock=clock.monotonic, sleeper=clock.sleep)

    result = run_bench_calibration(
        chip,
        data_dir=data_dir,
        tare_only=True,
        sample_count=10,
        prompt_fn=lambda _: "",
        output=io.StringIO(),
    )

    assert len(save_calls) == 1
    assert result.return_to_zero_error_g is None


def test_resolve_calibration_honors_env_gain_in_fallback_mode(tmp_path):
    fallback_json = tmp_path / "CalibrationDetails.json"
    fallback_json.write_text(json.dumps({"NAU7802_CALIBRATION_FACTOR": 42.1825}), encoding="utf-8")
    cal = resolve_calibration(
        data_dir=str(tmp_path),
        fallback_file=str(fallback_json),
        environ={ENV_GAIN: "64"},
    )
    assert cal.source == "fallback"
    assert cal.gain == 64


def test_chip_wait_and_read_default_timeout_covers_mlx_lock_hold():
    clock = FakeClock()
    bus = FakeSMBus(cr_ready_pattern=[False] * 500)
    chip = NAU7802Chip(bus=bus, clock=clock.monotonic, sleeper=clock.sleep)
    start = clock.now
    with pytest.raises(NAU7802TimeoutError, match=f"{MIN_SAMPLE_TIMEOUT_S:.3f}s"):
        chip.wait_and_read()
    assert (clock.now - start) >= MIN_SAMPLE_TIMEOUT_S


def test_chip_initialize_uses_longer_ldo_settle_and_init_flush():
    clock = FakeClock()
    bus = FakeSMBus(readings=[*range(10), 77777])
    chip = NAU7802Chip(bus=bus, clock=clock.monotonic, sleeper=clock.sleep)

    chip.initialize(gain=64, ldo_volts=3.0, sample_rate_sps=10)

    assert DEFAULT_LDO_SETTLE_S == 0.5
    assert DEFAULT_INIT_FLUSH_SAMPLES == 10
    assert DEFAULT_LDO_SETTLE_S in clock.sleeps
    assert chip.read_raw() == 77777


def test_sample_settled_window_flushes_stale_readings_first():
    clock = FakeClock()
    # 5 spiked pre-prompt / sinc3 transient readings discarded, then 10 clean samples
    bus = FakeSMBus(readings=[999_999, -999_999, 888_888, -888_888, 777_777] + [50_000] * 10)
    chip = NAU7802Chip(bus=bus, clock=clock.monotonic, sleeper=clock.sleep)

    mean, stddev, settled = sample_settled_window(chip, 10, clock=clock.monotonic)

    assert mean == pytest.approx(50_000.0)
    assert stddev == pytest.approx(0.0)
    assert settled is True


def test_bench_calibration_waits_for_zero_and_span_to_settle(tmp_path):
    zero_raw = 50_000
    loaded_raw = 250_000
    osc_zero = [zero_raw + (200 if i % 2 == 0 else -200) for i in range(10)]
    osc_span = [loaded_raw + (200 if i % 2 == 0 else -200) for i in range(10)]
    readings = (
        [zero_raw] * 10  # init flush
        + [zero_raw] * 5  # step 1 flush
        + osc_zero
        + [zero_raw] * 10  # settled zero
        + [loaded_raw] * 5  # step 2 flush
        + osc_span
        + [loaded_raw] * 10  # settled span
        + [zero_raw] * 15  # step 3 flush + rtz
    )
    clock = FakeClock()
    bus = FakeSMBus(readings=readings)
    chip = NAU7802Chip(bus=bus, clock=clock.monotonic, sleeper=clock.sleep)
    out = io.StringIO()

    result = run_bench_calibration(
        chip,
        data_dir=str(tmp_path / "data"),
        mass_g=1000.0,
        gain=64,
        sample_count=10,
        settle_stddev_g=1.0,
        max_settle_s=5.0,
        prompt_fn=lambda _: "",
        output=out,
        clock=clock.monotonic,
    )

    assert result.calibration.zero_offset == pytest.approx(zero_raw)
    assert result.calibration.calibration_factor == pytest.approx(200.0)
    assert "WARNING:" not in out.getvalue()


def test_driver_defaults_require_full_settled_window():
    assert DEFAULT_WINDOW_SIZE == 20
    assert DEFAULT_MIN_SETTLE_SAMPLES == DEFAULT_WINDOW_SIZE
    assert DEFAULT_SETTLE_STDDEV_G == 1.0
