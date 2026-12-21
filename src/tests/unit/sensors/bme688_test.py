"""
Unit test for the BME688 sensor module. The vendored BSEC extension is not
available on a workstation, so it is replaced by a fake that records how the
driver constructed it. All values are synthetic.
"""

import pickle
import struct
import sys
import threading
import time
from pathlib import Path
from types import ModuleType
from typing import Any, ClassVar
from unittest.mock import Mock, patch

import pytest

from drivers.BalenaTagReporter import (
    STATE_CALIBRATED,
    STATE_CALIBRATING,
    STATE_UNHEALTHY,
)
from drivers.sensors.bme688_bsec_config import (
    BSEC_CONFIG_33V_3S_4D,
    BSEC_CONFIG_BLOB_LENGTH,
)
from helpers.i2c_lock import DEFAULT_I2C_LOCK_PATH, I2CBusLock
from tests.unit.common.recording_lock import RecordingLock

CALIBRATION_SECONDS = 24 * 3600

SYNTHETIC_READING = {
    "temperature": 19.61,
    "raw_pressure": 102096.0,
    "humidity": 46.77,
    "raw_gas": 25376.685,
    "iaq": 25.0,
    "iaq_accuracy": 3,
    "static_iaq": 25.0,
    "co2_equivalent": 500.0,
    "breath_voc_equivalent": 0.5,
}


class FakeBME68X:
    """
    Fake BSEC extension. Imitates bme68x.BME68X.
    """

    instances: ClassVar[list] = []

    def __init__(self, i2c_address, debug_mode):
        self.i2c_address = i2c_address
        self.debug_mode = debug_mode
        self.call_order = []
        self.set_temp_offset_calls = []
        self.set_bsec_conf_calls = []
        self.set_bsec_state_calls = []
        self.set_sample_rate_calls = []
        self.get_bsec_state_calls = 0
        self.close_i2c_calls = 0
        # Overridable behaviour for failure-path tests.
        self.set_temp_offset_result = BSEC_OK
        self.set_temp_offset_error = None
        self.set_bsec_conf_result = BSEC_OK
        self.set_bsec_conf_error = None
        self.set_bsec_state_result = BSEC_OK
        self.set_sample_rate_result = BSEC_OK
        self.set_bsec_state_error = None
        self._configured_lp = False
        self.bsec_data = dict(SYNTHETIC_READING)
        FakeBME68X.instances.append(self)

    def set_temp_offset(self, offset):
        self.call_order.append("set_temp_offset")
        self.set_temp_offset_calls.append(offset)
        if self.set_temp_offset_error is not None:
            raise self.set_temp_offset_error
        return self.set_temp_offset_result

    def close_i2c(self):
        self.close_i2c_calls += 1
        return 0

    def set_bsec_conf(self, conf):
        self.call_order.append("set_bsec_conf")
        self.set_bsec_conf_calls.append(conf)
        if not isinstance(conf, list) or len(conf) != BSEC_CONFIG_BLOB_LENGTH:
            raise RuntimeError("Argument must be list of BSEC_MAX_PROPERTY_BLOB_SIZE integers")
        if self.set_bsec_conf_error is not None:
            raise self.set_bsec_conf_error
        if self.set_bsec_conf_result == BSEC_OK:
            self._configured_lp = True
        return self.set_bsec_conf_result

    def set_bsec_state(self, state):
        self.call_order.append("set_bsec_state")
        self.set_bsec_state_calls.append(state)
        if self.set_bsec_state_error is not None:
            raise self.set_bsec_state_error
        return self.set_bsec_state_result

    def set_sample_rate(self, sample_rate):
        self.call_order.append("set_sample_rate")
        self.set_sample_rate_calls.append(sample_rate)
        if self.set_sample_rate_result != BSEC_OK:
            return self.set_sample_rate_result
        if not self._configured_lp:
            # Mirrors BSEC_W_SU_SAMPLERATEMISMATCH when LP is subscribed
            # against BSEC's default ULP configuration.
            return 14
        return BSEC_OK

    def get_bsec_state(self):
        self.get_bsec_state_calls += 1
        return list(SYNTHETIC_STATE)

    def get_bsec_data(self):
        return self.bsec_data


def install_native_stubs():
    """
    The driver imports the compiled extension at module scope. Register fakes
    for it and its constant modules before the driver is imported.
    """
    FakeBME68X.instances = []
    bme68x_mod: Any = ModuleType("bme68x")
    bme68x_constants_mod: Any = ModuleType("bme68xConstants")
    bsec_constants_mod: Any = ModuleType("bsecConstants")
    bme68x_mod.BME68X = FakeBME68X
    bme68x_constants_mod.BME68X_ENABLE = 1
    bme68x_constants_mod.BME68X_PARALLEL_MODE = 1
    bsec_constants_mod.BSEC_SAMPLE_RATE_LP = 0.5
    stubs: dict[str, ModuleType] = {
        "bme68x": bme68x_mod,
        "bme68xConstants": bme68x_constants_mod,
        "bsecConstants": bsec_constants_mod,
    }
    patcher = patch.dict(sys.modules, stubs)
    patcher.start()
    return patcher


patcher = install_native_stubs()
from drivers.sensors.BME688 import (  # noqa: E402
    BME688,
    BSEC_OK,
    BSEC_STATE_BLOB_LENGTH,
    DEFAULT_TEMP_OFFSET_C,
    MAX_CALIBRATION_READ_FAILURES,
    MIN_CHECKPOINT_ACCURACY,
    POLL_INTERVAL_SECONDS,
    STATE_CHECKPOINT_INTERVAL_SECONDS,
    STATE_CHECKPOINT_RETRY_SECONDS,
)

# A synthetic curve of the size the vendored BSEC blob requires.
SYNTHETIC_STATE = [index % 256 for index in range(BSEC_STATE_BLOB_LENGTH)]


class RecordingReporter:
    """
    Stands in for BalenaTagReporter and records every requested state.
    """

    instances: ClassVar[list] = []

    def __init__(self):
        self.states = []
        self.closed = False
        RecordingReporter.instances.append(self)

    def set_state(self, state):
        self.states.append(state)
        return True

    def close(self):
        self.closed = True


class RecordingAccuracyReporter:
    """
    Stands in for the IAQ accuracy BalenaTagReporter and records set/clear calls.
    """

    instances: ClassVar[list] = []

    def __init__(self):
        self.states = []
        self.clear_calls = []
        self.closed = False
        RecordingAccuracyReporter.instances.append(self)

    def set_state(self, state):
        self.states.append(state)
        return True

    def clear_state(self, *, retire=False):
        self.clear_calls.append(retire)
        return True

    def close(self):
        self.closed = True


class StepClock:
    """
    Stands in for the driver's time() so the 24 hour completion window is
    reached immediately. The first reading starts the run; later readings report
    the elapsed time.
    """

    def __init__(self, elapsed):
        self.elapsed = elapsed
        self.readings = 0

    def __call__(self):
        self.readings += 1
        return 0.0 if self.readings == 1 else self.elapsed


class BoundedWakeup:
    """
    Stands in for the driver's cancellable wait. Wakes instantly and ends the
    calibration loop after a bounded number of waits so a run that must never
    complete still terminates.
    """

    def __init__(self, driver, limit=5):
        self._driver = driver
        self._limit = limit
        self.waits = 0

    def clear(self):
        pass

    def set(self):
        pass

    def wait(self, timeout=None):
        self.waits += 1
        if self.waits >= self._limit:
            self._driver.is_calibrating = False
        return False


def raise_unavailable(self, *args, **kwargs):
    raise RuntimeError("i2c unavailable")


@pytest.fixture(name="reporter")
def reporter_fixture():
    """
    Replace the openBalena reporter with a recording double.
    """
    RecordingReporter.instances = []
    with patch.object(BME688, "_createReporter", lambda self: RecordingReporter()):
        yield RecordingReporter


@pytest.fixture(name="accuracy_reporter")
def accuracy_reporter_fixture():
    """
    Replace the openBalena IAQ accuracy reporter with a recording double.
    """
    RecordingAccuracyReporter.instances = []
    with patch.object(BME688, "_createAccuracyReporter", lambda self: RecordingAccuracyReporter()):
        yield RecordingAccuracyReporter


@pytest.fixture(name="data_dir")
def data_dir_fixture(tmp_path):
    """
    Redirect the persistent calibration path to a temporary directory.
    """
    with patch.object(BME688, "_get_state_path", lambda self, name: Path(tmp_path) / name):
        yield tmp_path


def write_state(data_dir, contents):
    (data_dir / "bme688_state.txt").write_text(contents)


def build_driver(env=None, **kwargs):
    with patch.dict("os.environ", env or {}, clear=True):
        driver = BME688(**kwargs)
    # testing=True makes DriverBase.getEvent() read raw events instead of [event, callback]
    driver.testing = True
    driver.data = driver.createDataDict()
    return driver


def start_calibration(driver):
    driver.getEvent("CALIBRATE").set()
    driver.handleEvents()


def run_calibration_loop(driver, elapsed=CALIBRATION_SECONDS + 1):
    """
    Run one calibration pass to completion in the calling thread.
    """
    driver.is_calibrating = True
    with (
        patch("drivers.sensors.BME688.time", StepClock(elapsed)),
        patch("drivers.sensors.BME688.CALIBRATION_RETRY_DELAY_SECONDS", 0.0),
    ):
        driver._run_calibration_thread(generation=driver.calibration_generation)


def wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return False


def test_vendor_debug_output_is_off_by_default():
    driver = build_driver()
    assert driver.debug_mode == 0

    driver.initialize()

    assert driver.sensor.debug_mode == 0


def test_debug_output_is_opt_in_through_the_environment():
    driver = build_driver({"BME688_DEBUG_MODE": "1"})

    driver.initialize()

    assert driver.sensor.debug_mode == 1


def test_only_the_exact_value_one_enables_debug_output():
    driver = build_driver({"BME688_DEBUG_MODE": "true"})

    driver.initialize()

    assert driver.sensor.debug_mode == 0


def test_sensor_address_is_still_passed_positionally():
    driver = build_driver()
    driver.initialize()

    assert driver.sensor.i2c_address == 0x77


def test_measure_maps_bsec_data_onto_the_shared_dict():
    driver = build_driver()

    driver.initialize()
    driver.measure()

    assert driver.data["initialized"].value == 1
    assert driver.data["temperature(c)"].value == 19.61
    assert driver.data["pressure(kpa)"].value == pytest.approx(102.096)
    assert driver.data["humidity(%rh)"].value == 46.77
    assert driver.data["gas_resistance(ohms)"].value == pytest.approx(25376.685)
    assert driver.data["iaq"].value == 25.0
    assert driver.data["sIAQ"].value == 25.0
    assert driver.data["CO2-eq"].value == 500.0
    assert driver.data["bVOC-eq"].value == 0.5


def test_scan_payload_fields_are_unchanged():
    driver = build_driver()
    driver.initialize()

    assert set(driver.data) == {
        "temperature(c)",
        "pressure(kpa)",
        "humidity(%rh)",
        "gas_resistance(ohms)",
        "iaq",
        "iaq_accuracy",
        "sIAQ",
        "CO2-eq",
        "bVOC-eq",
        "initialized",
        "calibrated",
    }


def test_temporary_measurement_errors_do_not_change_the_tag(reporter, data_dir):
    write_state(data_dir, str(SYNTHETIC_STATE))
    driver = build_driver()
    driver.initialize()

    with patch.object(driver.sensor, "get_bsec_data", side_effect=OSError("bus error")):
        driver.measure()

    assert reporter.instances[0].states == [STATE_CALIBRATED]


def test_calibration_state_is_restored_on_initialize(reporter, data_dir):
    write_state(data_dir, str(SYNTHETIC_STATE))
    driver = build_driver()

    driver.initialize()

    assert driver.sensor.set_bsec_state_calls == [SYNTHETIC_STATE]
    assert driver.sensor.set_sample_rate_calls == [driver.sample_rate]
    assert driver.data["calibrated"].value == 1
    assert driver.has_valid_calibration is True
    assert reporter.instances[0].states == [STATE_CALIBRATED]


def test_missing_calibration_file_reports_unhealthy(reporter, data_dir):
    driver = build_driver()

    driver.initialize()

    assert driver.sensor.set_bsec_state_calls == []
    assert driver.data["calibrated"].value == 0
    assert driver.data["initialized"].value == 1
    assert reporter.instances[0].states == [STATE_UNHEALTHY]


@pytest.mark.parametrize(
    "contents",
    [
        "[not,valid]",
        "[]",
        "",
        "[1.5]",
        "not-a-list",
    ],
)
def test_malformed_calibration_file_reports_unhealthy(reporter, data_dir, contents):
    write_state(data_dir, contents)
    driver = build_driver()

    driver.initialize()

    assert driver.sensor.set_bsec_state_calls == []
    assert driver.data["calibrated"].value == 0
    assert driver.data["initialized"].value == 1
    assert reporter.instances[0].states == [STATE_UNHEALTHY]
    # The file is preserved for diagnosis.
    assert (data_dir / "bme688_state.txt").read_text() == contents


@pytest.mark.parametrize(
    "state",
    [
        SYNTHETIC_STATE[:-1],
        [*SYNTHETIC_STATE, 0],
        [1, 2, 3],
    ],
)
def test_incorrectly_sized_calibration_file_reports_unhealthy(reporter, data_dir, state):
    write_state(data_dir, str(state))
    driver = build_driver()

    driver.initialize()

    assert driver.sensor.set_bsec_state_calls == []
    assert driver.data["calibrated"].value == 0
    assert driver.data["initialized"].value == 1
    assert reporter.instances[0].states == [STATE_UNHEALTHY]
    assert (data_dir / "bme688_state.txt").exists()


def test_out_of_range_byte_values_are_rejected(reporter, data_dir):
    write_state(data_dir, str([999, *SYNTHETIC_STATE[1:]]))
    driver = build_driver()

    driver.initialize()

    assert driver.sensor.set_bsec_state_calls == []
    assert reporter.instances[0].states == [STATE_UNHEALTHY]


def test_rejected_calibration_state_reports_unhealthy(reporter, data_dir):
    write_state(data_dir, str(SYNTHETIC_STATE))
    driver = build_driver()
    driver.initialize()

    with patch.object(FakeBME68X, "set_bsec_state", return_value=-33):
        driver.initialize()

    assert driver.data["calibrated"].value == 0
    assert driver.data["initialized"].value == 1
    assert reporter.instances[1].states == [STATE_UNHEALTHY]


def test_calibration_restoration_exception_reports_unhealthy(reporter, data_dir):
    write_state(data_dir, str(SYNTHETIC_STATE))
    driver = build_driver()
    driver.initialize()

    with patch.object(FakeBME68X, "set_bsec_state", side_effect=ValueError("rejected")):
        driver.initialize()

    assert driver.data["calibrated"].value == 0
    assert reporter.instances[1].states == [STATE_UNHEALTHY]


def test_bsec_33v_lp_config_matches_vendored_artifact():
    repo_root = Path(__file__).resolve().parents[4]
    config_path = (
        repo_root
        / "bme68x-python-library-bsec2.6.1.0"
        / "bsec2-6-1-0_generic_release"
        / "algo"
        / "bsec_IAQ_Sel"
        / "config"
        / "bme688"
        / "bme688_sel_33v_3s_4d"
        / "bsec_selectivity.config"
    )
    raw = config_path.read_bytes()
    header_length = struct.unpack("<I", raw[:4])[0]

    assert header_length == BSEC_CONFIG_BLOB_LENGTH
    assert list(raw[4:]) == list(BSEC_CONFIG_33V_3S_4D)


def test_bsec_config_is_applied_before_state_and_sample_rate(reporter, data_dir):
    write_state(data_dir, str(SYNTHETIC_STATE))
    driver = build_driver()

    driver.initialize()

    assert driver.sensor.set_temp_offset_calls == [DEFAULT_TEMP_OFFSET_C]
    assert driver.sensor.set_bsec_conf_calls == [list(BSEC_CONFIG_33V_3S_4D)]
    assert driver.sensor.call_order == [
        "set_temp_offset",
        "set_bsec_conf",
        "set_bsec_state",
        "set_sample_rate",
    ]
    assert driver.data["initialized"].value == 1
    assert driver.data["calibrated"].value == 1
    assert reporter.instances[0].states == [STATE_CALIBRATED]


@pytest.mark.parametrize(
    "patch_kwargs",
    [
        {"return_value": -33},
        {"side_effect": RuntimeError("Could not set BSEC config")},
    ],
)
def test_bsec_config_failure_prevents_successful_initialization(reporter, data_dir, patch_kwargs):
    write_state(data_dir, str(SYNTHETIC_STATE))
    driver = build_driver()

    with patch.object(FakeBME68X, "set_bsec_conf", **patch_kwargs):
        driver.initialize()

    assert driver.failedToInit is True
    assert driver.data["initialized"].value == 0
    assert driver.data["calibrated"].value == 0
    assert driver.has_valid_calibration is False
    assert reporter.instances[0].states == [STATE_UNHEALTHY]


def test_sample_rate_failure_prevents_successful_initialization(reporter, data_dir):
    write_state(data_dir, str(SYNTHETIC_STATE))
    driver = build_driver()

    with patch.object(FakeBME68X, "set_sample_rate", return_value=-14):
        driver.initialize()

    assert driver.failedToInit is True
    assert driver.data["initialized"].value == 0
    assert driver.data["calibrated"].value == 0
    assert driver.has_valid_calibration is False
    assert reporter.instances[0].states == [STATE_UNHEALTHY]


def test_initialization_exception_reports_unhealthy(reporter, data_dir):
    driver = build_driver()

    with patch.object(FakeBME68X, "__init__", raise_unavailable):
        driver.initialize()

    assert driver.failedToInit is True
    assert driver.data["initialized"].value == 0
    assert reporter.instances[0].states == [STATE_UNHEALTHY]


def test_calibration_cannot_start_after_failed_initialization(reporter, data_dir):
    driver = build_driver()
    with patch.object(FakeBME68X, "__init__", raise_unavailable):
        driver.initialize()

    start_calibration(driver)

    assert driver.calibration_thread is None
    assert reporter.instances[0].states == [STATE_UNHEALTHY]


def test_calibration_start_reports_calibrating(reporter, data_dir):
    write_state(data_dir, str(SYNTHETIC_STATE))
    driver = build_driver()
    driver.initialize()
    release = threading.Event()

    with patch.object(driver, "_run_calibration_thread", lambda generation: release.wait(5)):
        start_calibration(driver)
        assert driver.calibration_thread is not None
        release.set()
        driver.calibration_thread.join(5)

    assert reporter.instances[0].states == [STATE_CALIBRATED, STATE_CALIBRATING]


def test_duplicate_calibration_start_is_ignored(reporter, data_dir):
    write_state(data_dir, str(SYNTHETIC_STATE))
    driver = build_driver()
    driver.initialize()
    release = threading.Event()
    started = threading.Event()

    def blocker(generation):
        started.set()
        release.wait(5)

    with patch.object(driver, "_run_calibration_thread", blocker):
        start_calibration(driver)
        assert started.wait(5)
        thread = driver.calibration_thread

        start_calibration(driver)
        assert driver.calibration_thread is thread

        release.set()
        thread.join(5)

    assert reporter.instances[0].states == [STATE_CALIBRATED, STATE_CALIBRATING]


def test_calibration_completion_saves_state_atomically(reporter, data_dir):
    driver = build_driver()
    driver.initialize()

    run_calibration_loop(driver)

    assert (data_dir / "bme688_state.txt").read_text() == str(SYNTHETIC_STATE)
    assert driver.data["calibrated"].value == 1
    assert driver.has_valid_calibration is True
    assert reporter.instances[0].states == [STATE_UNHEALTHY, STATE_CALIBRATED]
    assert list(data_dir.glob("*.tmp")) == []


def test_incomplete_elapsed_window_never_saves(reporter, data_dir):
    driver = build_driver()
    driver.initialize()
    driver.calibration_wakeup = BoundedWakeup(driver)

    run_calibration_loop(driver, elapsed=CALIBRATION_SECONDS - 1)

    assert not (data_dir / "bme688_state.txt").exists()
    assert driver.data["calibrated"].value == 0
    # The bounded wait ends the run, which reports the interrupted outcome.
    assert reporter.instances[0].states == [STATE_UNHEALTHY, STATE_UNHEALTHY]


def test_incomplete_accuracy_never_saves(reporter, data_dir):
    driver = build_driver()
    driver.initialize()
    driver.sensor.bsec_data = {**SYNTHETIC_READING, "iaq_accuracy": 2}
    driver.calibration_wakeup = BoundedWakeup(driver)

    run_calibration_loop(driver)

    assert not (data_dir / "bme688_state.txt").exists()
    assert driver.data["calibrated"].value == 0
    assert reporter.instances[0].states == [STATE_UNHEALTHY, STATE_UNHEALTHY]


def test_cancellation_while_waiting_for_sensor_data(reporter, data_dir):
    driver = build_driver()
    driver.initialize()
    driver.sensor.bsec_data = {}
    waiting = threading.Event()
    reading = driver.sensor.get_bsec_data

    def observed_reading():
        waiting.set()
        return reading()

    driver.sensor.get_bsec_data = observed_reading

    start_calibration(driver)
    assert waiting.wait(5)

    driver.getEvent("STOP_CALIBRATION").set()
    driver.handleEvents()
    # The cancellable wait wakes the worker immediately instead of after a
    # full polling interval.
    driver.calibration_thread.join(0.5)

    assert driver.calibration_thread is None
    assert driver.is_calibrating is False
    assert not (data_dir / "bme688_state.txt").exists()
    assert reporter.instances[0].states == [
        STATE_UNHEALTHY,
        STATE_CALIBRATING,
        STATE_UNHEALTHY,
    ]


def test_stop_request_while_idle_is_harmless(reporter, data_dir):
    write_state(data_dir, str(SYNTHETIC_STATE))
    driver = build_driver()
    driver.initialize()

    driver.getEvent("STOP_CALIBRATION").set()
    driver.handleEvents()

    assert driver.is_calibrating is False
    assert reporter.instances[0].states == [STATE_CALIBRATED]


def test_interrupted_calibration_recovers_to_prior_valid_calibration(reporter, data_dir):
    write_state(data_dir, str(SYNTHETIC_STATE))
    driver = build_driver()
    driver.initialize()

    with patch.object(driver, "_saveState") as save_state:
        driver.is_calibrating = False
        driver._run_calibration_thread(generation=driver.calibration_generation)

    assert save_state.call_count == 0
    assert reporter.instances[0].states == [STATE_CALIBRATED, STATE_CALIBRATED]


def test_failed_calibration_save_keeps_the_previous_file(reporter, data_dir):
    write_state(data_dir, str(SYNTHETIC_STATE))
    driver = build_driver()
    driver.initialize()

    with patch("drivers.sensors.BME688.os.replace", side_effect=OSError("read-only")):
        run_calibration_loop(driver)

    assert (data_dir / "bme688_state.txt").read_text() == str(SYNTHETIC_STATE)
    assert list(data_dir.glob("*.tmp")) == []
    assert driver.data["calibrated"].value == 1
    assert reporter.instances[0].states == [STATE_CALIBRATED, STATE_CALIBRATED]


def test_calibration_thread_exception_reports_unhealthy(reporter, data_dir):
    driver = build_driver()
    driver.initialize()
    driver.sensor.get_bsec_data = Mock(side_effect=OSError("bus error"))

    run_calibration_loop(driver)

    assert not (data_dir / "bme688_state.txt").exists()
    assert reporter.instances[0].states == [STATE_UNHEALTHY, STATE_UNHEALTHY]


def test_transient_read_errors_do_not_abort_calibration(reporter, data_dir):
    driver = build_driver()
    driver.initialize()
    low_accuracy = {**SYNTHETIC_READING, "iaq_accuracy": 2}
    # Fewer than MAX_CALIBRATION_READ_FAILURES errors, a valid reading that
    # resets the counter, then another transient burst before completion.
    sequence = (
        [OSError("transient i2c")] * (MAX_CALIBRATION_READ_FAILURES - 1)
        + [None, low_accuracy]
        + [OSError("transient bsec")] * (MAX_CALIBRATION_READ_FAILURES - 1)
        + [SYNTHETIC_READING]
    )
    driver.sensor.get_bsec_data = Mock(side_effect=sequence)
    driver.calibration_wakeup = BoundedWakeup(driver, limit=50)

    run_calibration_loop(driver)

    assert (data_dir / "bme688_state.txt").read_text() == str(SYNTHETIC_STATE)
    assert driver.data["calibrated"].value == 1
    assert reporter.instances[0].states == [STATE_UNHEALTHY, STATE_CALIBRATED]


def test_none_readings_do_not_reset_consecutive_calibration_failure_count(reporter, data_dir):
    driver = build_driver()
    driver.initialize()
    sequence = [OSError("bus error"), None, None] * MAX_CALIBRATION_READ_FAILURES
    driver.sensor.get_bsec_data = Mock(side_effect=sequence)
    driver.calibration_wakeup = BoundedWakeup(driver, limit=50)

    run_calibration_loop(driver)

    assert not (data_dir / "bme688_state.txt").exists()
    assert driver.data["calibrated"].value == 0
    assert reporter.instances[0].states == [STATE_UNHEALTHY, STATE_UNHEALTHY]


def test_save_state_write_failure_retains_the_previous_file(reporter, data_dir):
    write_state(data_dir, str(SYNTHETIC_STATE))
    driver = build_driver()
    driver.initialize()

    with patch("drivers.sensors.BME688.os.replace", side_effect=OSError("read-only")):
        assert driver._saveState(list(SYNTHETIC_STATE)) is False

    assert (data_dir / "bme688_state.txt").read_text() == str(SYNTHETIC_STATE)
    assert list(data_dir.glob("*.tmp")) == []


@pytest.mark.parametrize("state", [[], SYNTHETIC_STATE[:-1], "not-a-list"])
def test_save_state_rejects_an_unexpected_curve(reporter, data_dir, state):
    write_state(data_dir, str(SYNTHETIC_STATE))
    driver = build_driver()
    driver.initialize()

    assert driver._saveState(state) is False

    assert (data_dir / "bme688_state.txt").read_text() == str(SYNTHETIC_STATE)
    assert driver.has_valid_calibration is True


def test_an_exiting_worker_does_not_overwrite_a_newer_run(reporter, data_dir):
    driver = build_driver()
    driver.initialize()
    driver.is_calibrating = True
    driver.calibration_generation = 7

    with (
        patch.object(driver, "_saveState") as save_state,
        patch("drivers.sensors.BME688.time", StepClock(CALIBRATION_SECONDS + 1)),
    ):
        # An older run that exits after a newer run started owns nothing.
        driver._run_calibration_thread(generation=6)

    assert save_state.call_count == 0
    assert reporter.instances[0].states == [STATE_UNHEALTHY]
    assert driver.calibration_generation == 7


def test_measurement_continues_while_reporting_fails(reporter, data_dir):
    write_state(data_dir, str(SYNTHETIC_STATE))
    driver = build_driver()
    driver.initialize()
    driver.tag_reporter.set_state = Mock(side_effect=RuntimeError("tag backend down"))

    driver.measure()
    driver.measure()
    driver._reportState(STATE_CALIBRATING)

    assert driver.data["temperature(c)"].value == 19.61
    assert driver.data["initialized"].value == 1
    assert driver.tag_reporter.set_state.call_count == 1


def test_missing_openbalena_configuration_only_disables_reporting(data_dir, caplog):
    driver = build_driver()
    with patch.dict("os.environ", {}, clear=True), caplog.at_level("WARNING"):
        driver.initialize()
        driver._reportState(STATE_CALIBRATED)

    assert driver.tag_reporter is None
    assert driver.accuracy_reporter is None
    assert driver.data["initialized"].value == 1
    assert driver.data["calibrated"].value == 0
    warnings = [
        record for record in caplog.records if "device-tag reporting is disabled" in record.message
    ]
    assert len(warnings) == 1


def test_calibration_updates_shared_sensor_data_without_measure_stealing_samples(
    reporter, data_dir
):
    driver = build_driver()
    driver.initialize()

    sample_delivered = threading.Event()
    caller_threads = []
    remaining = [dict(SYNTHETIC_READING)]

    def destructive_get_bsec_data():
        caller_threads.append(threading.current_thread())
        if remaining:
            sample_delivered.set()
            return remaining.pop(0)
        return None

    driver.sensor.get_bsec_data = destructive_get_bsec_data

    start_calibration(driver)
    worker = driver.calibration_thread
    assert worker is not None

    # Calling measure() while calibration is active must not steal BSEC samples.
    for _ in range(5):
        driver.measure()

    assert sample_delivered.wait(5.0)
    assert wait_for(lambda: driver.data["temperature(c)"].value == 19.61)
    assert driver.data["pressure(kpa)"].value == pytest.approx(102.096)
    assert driver.data["CO2-eq"].value == 500.0
    assert driver.data["iaq_accuracy"].value == 3
    assert all(t is worker for t in caller_threads)

    # STOP_CALIBRATION must still be processed by measure(), and polling must resume after exit.
    driver.getEvent("STOP_CALIBRATION").set()
    driver.measure()
    worker.join(5.0)
    assert driver.calibration_thread is None

    updated = {**SYNTHETIC_READING, "temperature": 23.45}
    remaining.append(updated)
    driver.measure()
    assert driver.data["temperature(c)"].value == 23.45


def test_empty_bsec_dict_during_calibration_warmup_does_not_zero_shared_data(reporter, data_dir):
    driver = build_driver()
    driver.initialize()
    driver.data["temperature(c)"].value = 21.5

    driver.sensor.get_bsec_data = Mock(side_effect=[{}, {}, SYNTHETIC_READING])
    driver.calibration_wakeup = BoundedWakeup(driver, limit=10)

    run_calibration_loop(driver)

    assert driver.data["temperature(c)"].value == 19.61
    assert (data_dir / "bme688_state.txt").read_text() == str(SYNTHETIC_STATE)

    # If stopped while only empty {} dicts arrive, prior shared values stay intact.
    (data_dir / "bme688_state.txt").unlink()
    driver2 = build_driver()
    driver2.initialize()
    driver2.data["temperature(c)"].value = 21.5
    driver2.sensor.get_bsec_data = Mock(return_value={})
    driver2.calibration_wakeup = BoundedWakeup(driver2, limit=3)

    run_calibration_loop(driver2)

    assert driver2.data["temperature(c)"].value == 21.5
    assert driver2.data["calibrated"].value == 0


def test_kill_closes_the_reporter(reporter, accuracy_reporter, data_dir):
    driver = build_driver()
    driver.initialize()

    driver.kill()

    assert reporter.instances[0].closed is True
    assert accuracy_reporter.instances[0].closed is True
    assert driver.tag_reporter is None
    assert driver.accuracy_reporter is None


def test_calibrated_startup_removes_accuracy_tag_and_does_not_poll_in_measure(
    reporter, accuracy_reporter, data_dir
):
    write_state(data_dir, str(SYNTHETIC_STATE))
    driver = build_driver()
    driver.initialize()

    assert reporter.instances[0].states == [STATE_CALIBRATED]
    assert accuracy_reporter.instances[0].states == []
    assert accuracy_reporter.instances[0].clear_calls == [True]

    # Normal measurements on a calibrated bin never re-publish the accuracy tag.
    driver.sensor.bsec_data = {**SYNTHETIC_READING, "iaq_accuracy": 2}
    driver.measure()
    driver.sensor.bsec_data = {**SYNTHETIC_READING, "iaq_accuracy": 3}
    driver.measure()

    assert accuracy_reporter.instances[0].states == []
    assert accuracy_reporter.instances[0].clear_calls == [True]


def test_uncalibrated_burnin_publishes_accuracy_then_removes_tag_on_completion(
    reporter, accuracy_reporter, data_dir
):
    driver = build_driver()
    driver.initialize()

    assert reporter.instances[0].states == [STATE_UNHEALTHY]
    assert accuracy_reporter.instances[0].states == ["0"]
    assert accuracy_reporter.instances[0].clear_calls == []

    # Simulate progression 0 -> 1 -> 2 -> 3 across calibration samples.
    progression = [
        {**SYNTHETIC_READING, "iaq_accuracy": 1},
        {**SYNTHETIC_READING, "iaq_accuracy": 2},
        {**SYNTHETIC_READING, "iaq_accuracy": 3},
    ]
    driver.sensor.get_bsec_data = Mock(side_effect=progression)
    driver.calibration_wakeup = BoundedWakeup(driver, limit=10)

    run_calibration_loop(driver)

    assert reporter.instances[0].states == [STATE_UNHEALTHY, STATE_CALIBRATED]
    assert accuracy_reporter.instances[0].states == ["0", "1", "2", "3"]
    assert accuracy_reporter.instances[0].clear_calls == [True]

    # Post-calibration measure() no longer publishes accuracy updates.
    driver.sensor.get_bsec_data = Mock(return_value={**SYNTHETIC_READING, "iaq_accuracy": 2})
    driver.measure()
    assert accuracy_reporter.instances[0].states == ["0", "1", "2", "3"]


def test_failed_initialization_removes_accuracy_tag(reporter, accuracy_reporter, data_dir):
    driver = build_driver()

    with patch.object(FakeBME68X, "__init__", raise_unavailable):
        driver.initialize()

    assert reporter.instances[0].states == [STATE_UNHEALTHY]
    assert accuracy_reporter.instances[0].states == []
    assert accuracy_reporter.instances[0].clear_calls == [True]


def test_interrupted_recalibration_with_prior_valid_curve_removes_accuracy_tag(
    reporter, accuracy_reporter, data_dir
):
    write_state(data_dir, str(SYNTHETIC_STATE))
    driver = build_driver()
    driver.initialize()

    assert accuracy_reporter.instances[0].clear_calls == [True]

    with patch.object(driver, "_saveState") as save_state:
        driver.is_calibrating = False
        driver._run_calibration_thread(generation=driver.calibration_generation)

    assert save_state.call_count == 0
    assert reporter.instances[0].states == [STATE_CALIBRATED, STATE_CALIBRATED]
    assert accuracy_reporter.instances[0].clear_calls == [True, True]


def test_temp_offset_defaults_to_zero_and_reads_environment(reporter, data_dir):
    default_driver = build_driver()
    assert default_driver.temp_offset == 0.0
    default_driver.initialize()
    assert default_driver.sensor.set_temp_offset_calls == [0.0]

    configured_driver = build_driver({"BME688_TEMP_OFFSET": "2.25"})
    assert configured_driver.temp_offset == pytest.approx(2.25)
    configured_driver.initialize()
    assert configured_driver.sensor.set_temp_offset_calls == [pytest.approx(2.25)]


@pytest.mark.parametrize("raw_value", ["not-a-number", "nan", "inf", "-inf"])
def test_invalid_temp_offset_env_falls_back_to_zero(raw_value, caplog):
    with caplog.at_level("WARNING"):
        driver = build_driver({"BME688_TEMP_OFFSET": raw_value})

    assert driver.temp_offset == DEFAULT_TEMP_OFFSET_C
    assert any("BME688_TEMP_OFFSET" in record.message for record in caplog.records)


@pytest.mark.parametrize(
    "patch_kwargs",
    [
        {"return_value": -1},
        {"side_effect": RuntimeError("invalid offset")},
    ],
)
def test_temp_offset_failure_prevents_init_and_closes_i2c(reporter, data_dir, patch_kwargs):
    driver = build_driver()

    with patch.object(FakeBME68X, "set_temp_offset", **patch_kwargs):
        driver.initialize()

    assert driver.failedToInit is True
    assert driver.data["initialized"].value == 0
    assert driver.sensor is None
    assert FakeBME68X.instances[-1].close_i2c_calls == 1
    assert reporter.instances[0].states == [STATE_UNHEALTHY]


def test_polling_interval_fits_bsec_lp_jitter_window():
    driver = build_driver()
    # BSEC 2.x LP mode allows +/-6.25% (~187.5 ms) jitter around 3.0 s next_call.
    assert driver.loopTime == POLL_INTERVAL_SECONDS
    assert driver.loopTime <= 0.1875


def test_save_state_fsyncs_temp_file_and_parent_dir(reporter, data_dir):
    driver = build_driver()
    driver.initialize()
    fsync_fds = []

    with patch("drivers.sensors.BME688.os.fsync", side_effect=fsync_fds.append):
        assert driver._saveState(list(SYNTHETIC_STATE)) is True

    # Once for the temp file before atomic replace, once for the parent directory.
    assert len(fsync_fds) == 2
    assert (data_dir / "bme688_state.txt").read_text() == str(SYNTHETIC_STATE)


def test_periodic_checkpoint_saves_only_after_interval_and_min_accuracy(reporter, data_dir):
    write_state(data_dir, str(SYNTHETIC_STATE))
    updated_state = [(index + 1) % 256 for index in range(BSEC_STATE_BLOB_LENGTH)]
    now = [1000.0]

    with patch("drivers.sensors.BME688.monotonic", side_effect=lambda: now[0]):
        driver = build_driver()
        driver.initialize()
        driver.sensor.get_bsec_state = Mock(return_value=updated_state)

        # Before interval elapses: no checkpoint.
        now[0] += STATE_CHECKPOINT_INTERVAL_SECONDS - 10
        driver.sensor.bsec_data = {**SYNTHETIC_READING, "iaq_accuracy": 3}
        driver.measure()
        assert driver.sensor.get_bsec_state.call_count == 0

        # Interval elapsed, but accuracy below threshold: still no checkpoint.
        now[0] += 20
        driver.sensor.bsec_data = {
            **SYNTHETIC_READING,
            "iaq_accuracy": MIN_CHECKPOINT_ACCURACY - 1,
        }
        driver.measure()
        assert driver.sensor.get_bsec_state.call_count == 0

        # Interval elapsed and accuracy >= 2: checkpoint runs and persists state.
        driver.sensor.bsec_data = {
            **SYNTHETIC_READING,
            "iaq_accuracy": MIN_CHECKPOINT_ACCURACY,
        }
        driver.measure()
        assert driver.sensor.get_bsec_state.call_count == 1
        assert (data_dir / "bme688_state.txt").read_text() == str(updated_state)

        # Immediate next measurement does not save again until next interval.
        now[0] += 3.0
        driver.measure()
        assert driver.sensor.get_bsec_state.call_count == 1


def test_periodic_checkpoint_never_runs_for_uncalibrated_sensor(reporter, data_dir):
    now = [1000.0]
    with patch("drivers.sensors.BME688.monotonic", side_effect=lambda: now[0]):
        driver = build_driver()
        driver.initialize()
        driver.sensor.get_bsec_state = Mock(return_value=list(SYNTHETIC_STATE))

        now[0] += STATE_CHECKPOINT_INTERVAL_SECONDS * 2
        driver.sensor.bsec_data = {**SYNTHETIC_READING, "iaq_accuracy": 3}
        driver.measure()

        assert driver.sensor.get_bsec_state.call_count == 0
        assert not (data_dir / "bme688_state.txt").exists()


def test_periodic_checkpoint_backs_off_after_transient_failure(reporter, data_dir):
    write_state(data_dir, str(SYNTHETIC_STATE))
    now = [1000.0]

    with patch("drivers.sensors.BME688.monotonic", side_effect=lambda: now[0]):
        driver = build_driver()
        driver.initialize()
        driver.sensor.get_bsec_state = Mock(
            side_effect=[OSError("i2c busy"), list(SYNTHETIC_STATE)]
        )

        now[0] += STATE_CHECKPOINT_INTERVAL_SECONDS + 1
        driver.measure()
        assert driver.sensor.get_bsec_state.call_count == 1
        # Measurement itself still succeeded despite checkpoint failure.
        assert driver.data["temperature(c)"].value == 19.61

        # Within retry backoff window: no second attempt yet.
        now[0] += STATE_CHECKPOINT_RETRY_SECONDS - 10
        driver.measure()
        assert driver.sensor.get_bsec_state.call_count == 1

        # After backoff window: retry succeeds.
        now[0] += 20
        driver.measure()
        assert driver.sensor.get_bsec_state.call_count == 2


def test_kill_checkpoints_calibrated_state_and_closes_i2c(reporter, accuracy_reporter, data_dir):
    write_state(data_dir, str(SYNTHETIC_STATE))
    shutdown_state = [(index + 7) % 256 for index in range(BSEC_STATE_BLOB_LENGTH)]
    driver = build_driver()
    driver.initialize()
    sensor = driver.sensor
    sensor.get_bsec_state = Mock(return_value=shutdown_state)
    driver.measure()

    driver.kill()

    assert sensor.get_bsec_state.call_count == 1
    assert (data_dir / "bme688_state.txt").read_text() == str(shutdown_state)
    assert sensor.close_i2c_calls == 1
    assert driver.sensor is None


def test_kill_skips_checkpoint_when_uncalibrated_and_closes_i2c(
    reporter, accuracy_reporter, data_dir
):
    driver = build_driver()
    driver.initialize()
    sensor = driver.sensor
    sensor.get_bsec_state = Mock(return_value=list(SYNTHETIC_STATE))
    driver.measure()

    driver.kill()

    assert sensor.get_bsec_state.call_count == 0
    assert not (data_dir / "bme688_state.txt").exists()
    assert sensor.close_i2c_calls == 1
    assert driver.sensor is None


class SplitFakeBME68X(FakeBME68X):
    """Fake extension exposing split trigger/finish BSEC measurement methods."""

    def __init__(self, i2c_address, debug_mode):
        super().__init__(i2c_address, debug_mode)
        self.delay_us = 180_000
        self.trigger_calls = 0
        self.finish_calls = 0
        self.get_bsec_data_calls = 0
        self.trigger_error = None
        self.finish_error = None

    def trigger_bsec_measurement(self):
        self.trigger_calls += 1
        self.call_order.append("trigger_bsec_measurement")
        if self.trigger_error is not None:
            raise self.trigger_error
        return self.delay_us

    def finish_bsec_measurement(self):
        self.finish_calls += 1
        self.call_order.append("finish_bsec_measurement")
        if self.finish_error is not None:
            raise self.finish_error
        return self.bsec_data

    def get_bsec_data(self):
        self.get_bsec_data_calls += 1
        return super().get_bsec_data()


def test_bme688_defaults_to_shared_i2c_lock_and_is_picklable(tmp_path):
    default_driver = BME688()
    assert isinstance(default_driver._i2c_lock, I2CBusLock)
    assert default_driver._i2c_lock.lock_path == DEFAULT_I2C_LOCK_PATH

    custom_path = str(tmp_path / "custom_i2c1.lock")
    custom_driver = BME688(lock_path=custom_path)
    # multiprocessing.Event only pickles during Process spawn; clear events to
    # verify every other attribute on BME688 (including _i2c_lock and _sleep)
    # survives pickling across DriverManager worker startup.
    custom_driver.events = {}
    restored = pickle.loads(pickle.dumps(custom_driver))
    assert isinstance(restored._i2c_lock, I2CBusLock)
    assert restored._i2c_lock.lock_path == custom_path
    with restored._i2c_lock:
        assert Path(custom_path).exists()


def test_initialize_and_monolithic_measure_hold_i2c_lock_only_for_i2c_calls(reporter, data_dir):
    write_state(data_dir, str(SYNTHETIC_STATE))
    lock = RecordingLock()
    observed: list[tuple[str, int]] = []

    class ObservingFakeBME68X(FakeBME68X):
        def __init__(self, i2c_address, debug_mode):
            observed.append(("init", lock.depth))
            super().__init__(i2c_address, debug_mode)

        def set_temp_offset(self, offset):
            observed.append(("set_temp_offset", lock.depth))
            return super().set_temp_offset(offset)

        def set_bsec_conf(self, conf):
            observed.append(("set_bsec_conf", lock.depth))
            return super().set_bsec_conf(conf)

        def set_bsec_state(self, state):
            observed.append(("set_bsec_state", lock.depth))
            return super().set_bsec_state(state)

        def set_sample_rate(self, sample_rate):
            observed.append(("set_sample_rate", lock.depth))
            return super().set_sample_rate(sample_rate)

        def get_bsec_data(self):
            observed.append(("get_bsec_data", lock.depth))
            return super().get_bsec_data()

        def get_bsec_state(self):
            observed.append(("get_bsec_state", lock.depth))
            return super().get_bsec_state()

        def close_i2c(self):
            observed.append(("close_i2c", lock.depth))
            return super().close_i2c()

    driver = build_driver(i2c_lock=lock)
    with patch("drivers.sensors.BME688.BME68X", ObservingFakeBME68X):
        driver.initialize()

    driver.measure()
    with patch.object(driver.sensor, "get_bsec_data", side_effect=OSError("bus error")):
        driver.measure()
    driver.kill()

    assert observed == [
        ("init", 1),
        ("set_temp_offset", 0),
        ("set_bsec_conf", 0),
        ("set_bsec_state", 0),
        ("set_sample_rate", 0),
        ("get_bsec_data", 1),
        ("get_bsec_state", 0),
        ("close_i2c", 0),
    ]
    assert lock.depth == 0
    assert lock.entered == lock.exited == 3
    assert lock.max_depth == 1


def test_split_bsec_measurement_releases_locks_during_heater_dwell(reporter, data_dir):
    lock = RecordingLock()
    events: list[tuple[str, int]] = []
    slept: list[float] = []

    class ObservingSplitFake(SplitFakeBME68X):
        def trigger_bsec_measurement(self):
            events.append(("trigger", lock.depth))
            return super().trigger_bsec_measurement()

        def finish_bsec_measurement(self):
            events.append(("finish", lock.depth))
            return super().finish_bsec_measurement()

    driver = None

    def recording_sleep(duration_s: float) -> None:
        slept.append(duration_s)
        events.append(("sleep", lock.depth))
        assert lock.depth == 0
        # sensor_lock must also be released across the heater dwell.
        assert driver is not None
        assert driver.sensor_lock.acquire(blocking=False)
        driver.sensor_lock.release()

    driver = build_driver(i2c_lock=lock, sleeper=recording_sleep)
    with patch("drivers.sensors.BME688.BME68X", ObservingSplitFake):
        driver.initialize()

    driver.measure()

    assert events == [("trigger", 1), ("sleep", 0), ("finish", 1)]
    assert slept == [pytest.approx(0.18)]
    assert driver.sensor.trigger_calls == 1
    assert driver.sensor.finish_calls == 1
    assert driver.sensor.get_bsec_data_calls == 0
    assert driver.data["temperature(c)"].value == 19.61
    assert lock.depth == 0
    # 1 for initialize(), 1 for trigger(), 1 for finish()
    assert lock.entered == lock.exited == 3


def test_split_bsec_measurement_skips_sleep_and_finish_when_not_due(reporter, data_dir):
    lock = RecordingLock()
    slept: list[float] = []
    driver = build_driver(i2c_lock=lock, sleeper=slept.append)

    with patch("drivers.sensors.BME688.BME68X", SplitFakeBME68X):
        driver.initialize()

    driver.sensor.delay_us = None
    driver.measure()

    assert slept == []
    assert driver.sensor.trigger_calls == 1
    assert driver.sensor.finish_calls == 0
    assert lock.depth == 0
    assert lock.entered == lock.exited == 2


def test_split_bsec_measurement_releases_lock_on_trigger_and_finish_errors(reporter, data_dir):
    lock = RecordingLock()
    slept: list[float] = []
    driver = build_driver(i2c_lock=lock, sleeper=slept.append)

    with patch("drivers.sensors.BME688.BME68X", SplitFakeBME68X):
        driver.initialize()

    driver.sensor.trigger_error = OSError("trigger failed")
    driver.measure()
    assert slept == []
    assert driver.sensor.finish_calls == 0
    assert lock.depth == 0

    driver.sensor.trigger_error = None
    driver.sensor.finish_error = OSError("finish failed")
    driver.measure()
    assert slept == [pytest.approx(0.18)]
    assert driver.sensor.finish_calls == 1
    assert lock.depth == 0
    assert lock.entered == lock.exited


def test_split_calibration_cancels_during_heater_dwell_without_holding_i2c_lock(reporter, data_dir):
    lock = RecordingLock()
    triggered = threading.Event()

    class LongDwellSplitFake(SplitFakeBME68X):
        def __init__(self, i2c_address, debug_mode):
            super().__init__(i2c_address, debug_mode)
            self.delay_us = 5_000_000  # 5 s dwell; STOP_CALIBRATION must wake immediately

        def trigger_bsec_measurement(self):
            result = super().trigger_bsec_measurement()
            triggered.set()
            return result

    driver = build_driver(i2c_lock=lock)
    with patch("drivers.sensors.BME688.BME68X", LongDwellSplitFake):
        driver.initialize()

    start_calibration(driver)
    assert triggered.wait(5.0)
    # Wait briefly until the worker exits trigger_bsec_measurement and enters wakeup.wait.
    assert wait_for(lambda: lock.depth == 0, timeout=1.0)

    driver.getEvent("STOP_CALIBRATION").set()
    driver.handleEvents()
    driver.calibration_thread.join(0.5)

    assert driver.calibration_thread is None
    assert driver.is_calibrating is False
    assert driver.sensor.finish_calls == 0
    assert lock.depth == 0
    assert not (data_dir / "bme688_state.txt").exists()
    assert reporter.instances[0].states == [
        STATE_UNHEALTHY,
        STATE_CALIBRATING,
        STATE_UNHEALTHY,
    ]


def test_split_bsec_measurement_skips_sleep_when_delay_is_zero(reporter, data_dir):
    lock = RecordingLock()
    slept: list[float] = []
    driver = build_driver(i2c_lock=lock, sleeper=slept.append)

    with patch("drivers.sensors.BME688.BME68X", SplitFakeBME68X):
        driver.initialize()

    driver.sensor.delay_us = 0
    driver.measure()

    assert slept == []
    assert driver.sensor.trigger_calls == 1
    assert driver.sensor.finish_calls == 1
    assert driver.data["temperature(c)"].value == 19.61
    assert lock.depth == 0
    assert lock.entered == lock.exited == 3


def test_split_bsec_measurement_skips_finish_if_sensor_closed_during_dwell(reporter, data_dir):
    lock = RecordingLock()
    driver = None

    def close_during_dwell(_duration_s: float) -> None:
        assert driver is not None
        driver._closeSensor()

    driver = build_driver(i2c_lock=lock, sleeper=close_during_dwell)
    with patch("drivers.sensors.BME688.BME68X", SplitFakeBME68X):
        driver.initialize()

    sensor = driver.sensor
    driver.measure()

    assert sensor.trigger_calls == 1
    assert sensor.finish_calls == 0
    assert sensor.close_i2c_calls == 1
    assert driver.sensor is None
    assert lock.depth == 0


def test_close_sensor_acquires_sensor_lock_before_closing_i2c(reporter, data_dir):
    driver = build_driver()
    driver.initialize()
    sensor = driver.sensor
    events: list[str] = []
    closed_event = threading.Event()

    def recording_close() -> int:
        events.append("close_i2c")
        closed_event.set()
        return 0

    sensor.close_i2c = recording_close
    assert driver.sensor_lock is not None
    with driver.sensor_lock:
        closer = threading.Thread(target=driver._closeSensor)
        closer.start()
        assert not closed_event.wait(0.05)
        events.append("released_sensor_lock")

    closer.join(timeout=1.0)
    assert events == ["released_sensor_lock", "close_i2c"]
    assert driver.sensor is None


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
