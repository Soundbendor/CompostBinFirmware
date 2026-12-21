"""
Abstraction layer for the BME688 gas sensor
"""

from __future__ import annotations

import logging
import math
import os
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
from multiprocessing import Event, Value
from pathlib import Path
from time import monotonic, sleep, time
from typing import Any

import bme68xConstants as bme_cnst  # ty: ignore[import-not-found]  # noqa: N813
import bsecConstants as bsec  # ty: ignore[import-not-found]  # noqa: N813
from bme68x import BME68X  # ty: ignore[import-not-found]

from drivers.BalenaTagReporter import (
    ACCURACY_MIN_INTERVAL_SECONDS,
    ACCURACY_TAG_KEY,
    STATE_CALIBRATED,
    STATE_CALIBRATING,
    STATE_UNHEALTHY,
    BalenaTagReporter,
)
from drivers.DriverBase import DriverBase
from drivers.sensors.bme688_bsec_config import (
    BSEC_CONFIG_33V_3S_4D,
    BSEC_CONFIG_BLOB_LENGTH,
)
from helpers.atomic_io import atomic_write_text
from helpers.i2c_lock import DEFAULT_I2C_LOCK_PATH, I2CBusLock

# BSEC_OK from the vendored bsec_datatypes.h
BSEC_OK = 0
# BSEC_MAX_STATE_BLOB_SIZE of the bsec_IAQ_Sel algo built by the Docker image.
BSEC_STATE_BLOB_LENGTH = 238
# Consecutive get_bsec_data() exceptions allowed before aborting 24h calibration.
MAX_CALIBRATION_READ_FAILURES = 5
CALIBRATION_RETRY_DELAY_SECONDS = 1.0
# BSEC 2.x LP mode allows +/-6.25% (~187.5 ms) jitter around its 3.0 s next_call.
POLL_INTERVAL_SECONDS = 0.1
# Additional enclosure self-heating offset (degC) passed via BSEC_INPUT_HEATSOURCE.
TEMP_OFFSET_ENV_VAR = "BME688_TEMP_OFFSET"
DEFAULT_TEMP_OFFSET_C = 0.0
# Periodic state persistence for calibrated sensors (retains 4-day BSEC adaptation).
STATE_CHECKPOINT_INTERVAL_SECONDS = 6 * 3600
STATE_CHECKPOINT_RETRY_SECONDS = 300.0
MIN_CHECKPOINT_ACCURACY = 2


class BME688(DriverBase):
    """
    Basic constructor for the BME688

    :param i2c_address: The given I2C address this device is registered with
    """

    def __init__(
        self,
        i2c_address=0x77,
        *,
        i2c_lock: AbstractContextManager[Any] | None = None,
        lock_path: str = DEFAULT_I2C_LOCK_PATH,
        sleeper: Callable[[float], None] = sleep,
    ):
        super().__init__("BME688")

        self.i2c_address = i2c_address
        self._i2c_lock: AbstractContextManager[Any] = (
            i2c_lock if i2c_lock is not None else I2CBusLock(lock_path)
        )
        self._sleep = sleeper
        self.sensor: Any = None
        self.failedToInit = False
        self.sample_rate = bsec.BSEC_SAMPLE_RATE_LP
        self.heater_status = bme_cnst.BME68X_ENABLE
        self.parallel_mode = bme_cnst.BME68X_PARALLEL_MODE
        self.temp_prof = [320, 100, 100, 100, 200, 200, 200, 320, 320, 320]
        self.dur_prof = [5, 2, 10, 30, 5, 5, 5, 5, 5, 5]
        self.bsec_config = BSEC_CONFIG_33V_3S_4D
        self.calibration_file = "bme688_state.txt"
        self.debug_mode = self._readDebugMode()
        self.temp_offset = self._readTempOffset()
        self.events = {"CALIBRATE": Event(), "STOP_CALIBRATION": Event()}

        # Threading and calibration state.
        # The thread primitives are built in initialize(), which runs in the
        # child process: DriverManager pickles this instance to start its
        # process, and threading primitives cannot cross a process boundary.
        self.sensor_lock: threading.Lock | None = None
        self.calibration_lock: threading.Lock | None = None
        self.calibration_wakeup: Any = None
        self.is_calibrating = False
        self.calibration_thread: threading.Thread | None = None
        self.calibration_generation = 0

        # Calibration truth, kept out of the shared sensor dictionary so scan
        # payloads are unchanged.
        self.has_valid_calibration = False
        self._last_state_save_time: float | None = None
        self._last_checkpoint_attempt_time: float | None = None

        # Created during initialize(), inside the driver process, because they
        # own worker threads and SDK clients.
        self.tag_reporter = None
        self.accuracy_reporter = None

        # Poll within BSEC LP's +/-187.5 ms window around its 3.0 s next_call.
        self.setLoopTime(POLL_INTERVAL_SECONDS)

        self.startTime = time()

    """
    Read the BME688 extension's debug flag from
    the environment. "1" enables debug output.
    """

    def _readDebugMode(self) -> int:
        return 1 if os.environ.get("BME688_DEBUG_MODE") == "1" else 0

    """
    Read the enclosure temperature self-heating offset (degC) from the
    environment. Defaults to 0.0 degC when unset or invalid.
    """

    def _readTempOffset(self) -> float:
        raw = os.environ.get(TEMP_OFFSET_ENV_VAR)
        if raw is None or not raw.strip():
            return DEFAULT_TEMP_OFFSET_C

        try:
            value = float(raw)
        except ValueError:
            logging.warning(
                "Invalid %s=%r; defaulting to %.1f C",
                TEMP_OFFSET_ENV_VAR,
                raw,
                DEFAULT_TEMP_OFFSET_C,
            )
            return DEFAULT_TEMP_OFFSET_C

        if not math.isfinite(value):
            logging.warning(
                "Non-finite %s=%r; defaulting to %.1f C",
                TEMP_OFFSET_ENV_VAR,
                raw,
                DEFAULT_TEMP_OFFSET_C,
            )
            return DEFAULT_TEMP_OFFSET_C

        return value

    """
    Initialize the BME688 to begin taking sensor readings, then publish the
    resulting calibration tag.
    """

    def initialize(self):
        self.tag_reporter = self._createReporter()
        self.accuracy_reporter = self._createAccuracyReporter()
        self.has_valid_calibration = False
        self._last_state_save_time = None
        self._last_checkpoint_attempt_time = None

        try:
            self.sensor_lock = threading.Lock()
            self.calibration_lock = threading.Lock()
            self.calibration_wakeup = threading.Event()
            with self._i2c_lock:
                self.sensor = BME68X(self.i2c_address, self.debug_mode)

            if not self._configureTempOffset():
                raise RuntimeError("BSEC rejected the configured temperature offset")

            if not self._configureBsec():
                raise RuntimeError("BSEC rejected the sensor configuration")

            # read config file
            state_int = self._readState(self.calibration_file)
            self.data["calibrated"].value = 1 if self._applyState(state_int) else 0
            if self.has_valid_calibration:
                self._last_state_save_time = monotonic()

            if not self._configureSampleRate():
                raise RuntimeError("BSEC rejected the configured sample rate")

            logging.info("Initialization complete!")
            self.initialized = True
            self.data["initialized"].value = 1
            if self.has_valid_calibration:
                self._reportState(STATE_CALIBRATED)
                self._clearAccuracyTag()
            else:
                self._reportState(STATE_UNHEALTHY)
                self._reportAccuracy(0)
        except Exception as e:
            logging.error(f"An error occured intializing BME688: {e}")
            self._closeSensor()
            self.failedToInit = True
            self.initialized = False
            self.has_valid_calibration = False
            self.data["initialized"].value = 0
            self.data["calibrated"].value = 0
            self._reportState(STATE_UNHEALTHY)
            self._clearAccuracyTag()

    """
    Measure and store the readings from the BME688.
    Now uses bme68x library with BSEC 2.0 to calculate IAQ, sIAQ, CO2-eq, and bVOC-eq.
    """

    def _applyReading(self, bsec_data: dict) -> None:
        self.data["temperature(c)"].value = bsec_data.get("temperature", 0.0)
        # raw_pressure is returned in Pa, converting to kPa
        self.data["pressure(kpa)"].value = bsec_data.get("raw_pressure", 0.0) / 1000.0

        self.data["humidity(%rh)"].value = bsec_data.get("humidity", 0.0)

        # Measure gas resistance
        self.data["gas_resistance(ohms)"].value = bsec_data.get("raw_gas", 0.0)

        # BSEC metrics
        self.data["iaq"].value = bsec_data.get("iaq", 0.0)
        self.data["iaq_accuracy"].value = bsec_data.get("iaq_accuracy", 0)
        self.data["sIAQ"].value = bsec_data.get("static_iaq", 0.0)
        self.data["CO2-eq"].value = bsec_data.get("co2_equivalent", 0.0)
        self.data["bVOC-eq"].value = bsec_data.get("breath_voc_equivalent", 0.0)

        if self.is_calibrating or not self.has_valid_calibration:
            self._reportAccuracy(self.data["iaq_accuracy"].value)

    def _call_locked_i2c(self, sensor: Any, fn: Callable[[], Any]) -> Any:
        sensor_lock = self.sensor_lock
        if sensor_lock is None:
            return None
        with sensor_lock:
            if self.sensor is not sensor:
                return None
            with self._i2c_lock:
                return fn()

    def _read_bsec_sample(self, *, wakeup: Any | None = None) -> dict[str, Any] | None:
        """Read one BSEC sample while holding ``self._i2c_lock`` only for wire I/O.

        When the native extension exposes ``trigger_bsec_measurement`` and
        ``finish_bsec_measurement``, the 140-320 ms forced-mode heater dwell runs
        outside both ``self._i2c_lock`` and ``self.sensor_lock`` so NAU7802 and
        MLX90640 are not stalled on ``/dev/i2c-1``. Falls back to locked
        ``get_bsec_data()`` if an older extension or test double is loaded.
        """
        sensor = self.sensor
        if sensor is None:
            return None

        trigger = getattr(sensor, "trigger_bsec_measurement", None)
        finish = getattr(sensor, "finish_bsec_measurement", None)

        if callable(trigger) and callable(finish):
            delay_us = self._call_locked_i2c(sensor, trigger)
            if delay_us is None:
                return None

            delay_s = max(0.0, float(delay_us) / 1_000_000.0)
            if delay_s > 0.0:
                if wakeup is not None:
                    if wakeup.wait(delay_s) or not self.is_calibrating:
                        return None
                else:
                    self._sleep(delay_s)

            return self._call_locked_i2c(sensor, finish)

        return self._call_locked_i2c(sensor, sensor.get_bsec_data)

    def measure(self):
        # Always check events, even if sensor isn't ready,
        # but the handler must be safe.
        self.handleEvents()

        if self.sensor is None or self.failedToInit:
            return

        if self.is_calibrating and self._calibrationWorkerActive():
            # The active calibration worker polls get_bsec_data() and updates
            # self.data; polling from both threads steals destructive 3s BSEC samples.
            return

        try:
            bsec_data = self._read_bsec_sample()

            if not bsec_data:
                # The sensor may not have data ready immediately
                return

            self._applyReading(bsec_data)
            self._maybeCheckpointState(bsec_data.get("iaq_accuracy", 0))

        except Exception as e:
            logging.error(f"The following error occured while attempting to read data: {e}")

    """
    Create a dictionary of the data that this sensor will output
    """

    def createDataDict(self):
        self.data = {
            "temperature(c)": Value("d", 0.0),
            "pressure(kpa)": Value("d", 0.0),
            "humidity(%rh)": Value("d", 0.0),
            "gas_resistance(ohms)": Value("d", 0.0),
            "iaq": Value("d", 0.0),
            "iaq_accuracy": Value("i", 0),
            "sIAQ": Value("d", 0.0),
            "CO2-eq": Value("d", 0.0),
            "bVOC-eq": Value("d", 0.0),
            "initialized": Value("i", 0),
            "calibrated": Value("i", 0),
        }
        return self.data

    """
    Build the openBalena device-tag reporter. It owns a worker thread and an SDK
    client, so it is created here rather than in the constructor.
    """

    def _createReporter(self) -> BalenaTagReporter | None:
        return BalenaTagReporter.from_environment()

    def _createAccuracyReporter(self) -> BalenaTagReporter | None:
        return BalenaTagReporter.from_environment(
            tag_key=ACCURACY_TAG_KEY,
            min_interval_seconds=ACCURACY_MIN_INTERVAL_SECONDS,
            warn_on_missing=False,
        )

    """
    Publish a calibration tag value. Reporting failures stay inside the
    reporter, so a tag problem never interrupts measurement or calibration.
    """

    def _reportState(self, state: str) -> None:
        reporter = self.tag_reporter
        if reporter is None:
            return

        try:
            reporter.set_state(state)
        except Exception as e:
            logging.error(f"Unexpected error while reporting calibration state: {type(e).__name__}")

    def _reportAccuracy(self, accuracy: int) -> None:
        reporter = self.accuracy_reporter
        if reporter is None:
            return

        try:
            reporter.set_state(str(int(accuracy)))
        except Exception as e:
            logging.error(f"Unexpected error while reporting IAQ accuracy: {type(e).__name__}")

    def _clearAccuracyTag(self) -> None:
        reporter = self.accuracy_reporter
        if reporter is None:
            return

        try:
            reporter.clear_state(retire=True)
        except Exception as e:
            logging.error(f"Unexpected error while clearing IAQ accuracy tag: {type(e).__name__}")

    """
    Report the outcome of one calibration run unless a newer run already owns
    the calibration state.
    """

    def _reportCalibrationOutcome(self, generation: int, saved: bool) -> None:
        calibration_lock = self.calibration_lock
        if calibration_lock is None:
            return
        with calibration_lock:
            if generation != self.calibration_generation:
                return
            healthy = saved or self.has_valid_calibration

        if healthy:
            self._reportState(STATE_CALIBRATED)
            self._clearAccuracyTag()
        else:
            self._reportState(STATE_UNHEALTHY)

    """
    True while this run is still the one that owns calibration state.
    """

    def _ownsCalibration(self, generation: int) -> bool:
        calibration_lock = self.calibration_lock
        if calibration_lock is None:
            return False
        with calibration_lock:
            return generation == self.calibration_generation

    def handleEvents(self):
        calibrate_event = self.getEvent("CALIBRATE")
        if calibrate_event.is_set():
            logging.info("CALIBRATE event is SET.")
            calibration_lock = self.calibration_lock
            calibration_wakeup = self.calibration_wakeup
            if (
                not self.initialized
                or self.sensor is None
                or self.failedToInit
                or calibration_lock is None
                or calibration_wakeup is None
            ):
                logging.error("Cannot calibrate: Sensor is not initialized.")
            elif self.is_calibrating or self._calibrationWorkerActive():
                logging.info("Calibration already running. Ignoring duplicate request.")
            else:
                logging.info("Starting background calibration thread.")
                calibration_wakeup.clear()
                with calibration_lock:
                    self.calibration_generation += 1
                    generation = self.calibration_generation
                    self.is_calibrating = True
                    self.calibration_thread = threading.Thread(
                        target=self._run_calibration_thread,
                        args=(generation,),
                        daemon=True,
                    )
                    self.calibration_thread.start()
                self._reportState(STATE_CALIBRATING)
                self._reportAccuracy(self.data["iaq_accuracy"].value)
            calibrate_event.clear()

        if self.getEvent("STOP_CALIBRATION").is_set():
            logging.info("STOP_CALIBRATION event is SET.")
            if self.is_calibrating:
                logging.info("Interrupting calibration thread.")
                self.is_calibrating = False
                # Wake the worker even while it waits for sensor data.
                if self.calibration_wakeup is not None:
                    self.calibration_wakeup.set()
            self.getEvent("STOP_CALIBRATION").clear()

    def _calibrationWorkerActive(self) -> bool:
        thread = self.calibration_thread
        return thread is not None and thread.is_alive()

    """
    Hand the saved calibration curve to the native extension. The file is left
    untouched on failure so it stays available for diagnosis.
    """

    def _applyState(self, state_int: list[int] | None) -> bool:
        if not state_int:
            logging.error("BME688 is missing calibration curve")
            return False

        if len(state_int) != BSEC_STATE_BLOB_LENGTH:
            logging.error(
                "BME688 calibration curve holds %d bytes, expected %d. Keeping the file.",
                len(state_int),
                BSEC_STATE_BLOB_LENGTH,
            )
            return False

        if not all(isinstance(value, int) and 0 <= value <= 255 for value in state_int):
            logging.error("BME688 calibration curve holds non-byte values. Keeping the file.")
            return False

        try:
            result = self.sensor.set_bsec_state(state_int)
        except Exception as e:
            logging.error(f"BME688 rejected the saved calibration curve: {e}")
            return False

        if result != BSEC_OK:
            logging.error(
                "BME688 rejected the saved calibration curve: native status %s",
                result,
            )
            return False

        self.has_valid_calibration = True
        return True

    """
    Configure the enclosure temperature offset on the native extension,
    returning False when the extension rejects it.
    """

    def _configureTempOffset(self) -> bool:
        try:
            result = self.sensor.set_temp_offset(self.temp_offset)
        except Exception as e:
            logging.error(f"BME688 temperature offset configuration failed: {e}")
            return False

        if result != BSEC_OK:
            logging.error(
                "BME688 temperature offset configuration failed: native status %s",
                result,
            )
            return False

        return True

    """
    Configure the BSEC algorithm with the matching 3.3V LP configuration blob,
    returning False when the native extension rejects it.
    """

    def _configureBsec(self) -> bool:
        if len(self.bsec_config) != BSEC_CONFIG_BLOB_LENGTH:
            logging.error(
                "BME688 BSEC config holds %d bytes, expected %d",
                len(self.bsec_config),
                BSEC_CONFIG_BLOB_LENGTH,
            )
            return False

        try:
            result = self.sensor.set_bsec_conf(list(self.bsec_config))
        except Exception as e:
            logging.error(f"BME688 BSEC configuration failed: {e}")
            return False

        if result != BSEC_OK:
            logging.error("BME688 BSEC configuration failed: native status %s", result)
            return False

        return True

    """
    Configure the BSEC sample rate, returning False when the native extension
    rejects it.
    """

    def _configureSampleRate(self) -> bool:
        try:
            result = self.sensor.set_sample_rate(self.sample_rate)
        except Exception as e:
            logging.error(f"BME688 sample rate configuration failed: {e}")
            return False

        if result != BSEC_OK:
            logging.error("BME688 sample rate configuration failed: native status %s", result)
            return False

        return True

    """
    Background thread that runs for 24 hours, polls data, and saves state.
    """

    def _run_calibration_thread(self, generation: int):
        start_time = time()
        duration = 24 * 3600  # 24 hours
        log_interval = 60  # Log data every minute
        last_log = 0

        logging.info("BME688 Calibration thread started.")
        consecutive_failures = 0

        try:
            # 1: Run 24hr data collection loop
            while self.is_calibrating:
                state = None
                while not state and self.is_calibrating:
                    try:
                        state = self._read_bsec_sample(wakeup=self.calibration_wakeup)
                    except Exception as e:
                        consecutive_failures += 1
                        if consecutive_failures >= MAX_CALIBRATION_READ_FAILURES:
                            raise
                        logging.warning(
                            "Transient BME688 read error during calibration (%d/%d): %s",
                            consecutive_failures,
                            MAX_CALIBRATION_READ_FAILURES,
                            e,
                        )
                        if self.calibration_wakeup is not None:
                            self.calibration_wakeup.wait(CALIBRATION_RETRY_DELAY_SECONDS)
                        continue

                    if not state and self.calibration_wakeup is not None:
                        # allow the thread to sleep, release the lock on bme688
                        self.calibration_wakeup.wait(POLL_INTERVAL_SECONDS)

                if not state:
                    break

                consecutive_failures = 0
                self._applyReading(state)

                elapsed = time() - start_time
                accuracy = state.get("iaq_accuracy", 0)
                iaq = state.get("iaq", 0)

                # Termination condition: 24h passed AND accuracy is 3
                if elapsed >= duration and accuracy >= 3:
                    logging.info("24h Calibration period complete. Saving sensor state.")
                    break

                if time() - last_log > log_interval:
                    logging.info(
                        f"Calibration in progress: {int(elapsed)}s elapsed. IAQ: {iaq}, Accuracy: {accuracy}"
                    )
                    last_log = time()

                if self.calibration_wakeup is not None:
                    self.calibration_wakeup.wait(POLL_INTERVAL_SECONDS)

            if not self.is_calibrating:
                logging.info("Calibration interrupted by user.")
                self._reportCalibrationOutcome(generation, saved=False)
                return

            # 2: Save state file
            if not self._ownsCalibration(generation):
                logging.info("Calibration superseded by a newer run. Not saving.")
                return

            sensor_lock = self.sensor_lock
            if sensor_lock is None:
                self._reportCalibrationOutcome(generation, saved=False)
                return
            with sensor_lock:
                if self.sensor is None:
                    self._reportCalibrationOutcome(generation, saved=False)
                    return
                state_int = self.sensor.get_bsec_state()

            saved = self._saveState(state_int)
            if saved:
                self.data["calibrated"].value = 1
                self._last_state_save_time = monotonic()
            self._reportCalibrationOutcome(generation, saved=saved)

        except Exception as e:
            logging.error(f"Error during calibration thread: {e}")
            self._reportCalibrationOutcome(generation, saved=False)
        finally:
            calibration_lock = self.calibration_lock
            if calibration_lock is not None:
                with calibration_lock:
                    if generation == self.calibration_generation:
                        self.is_calibrating = False
                        self.calibration_thread = None

    """
    Periodically persist the adapted BSEC state for already-calibrated sensors
    once IAQ accuracy reaches MIN_CHECKPOINT_ACCURACY, so ongoing 4-day
    background adaptation survives reboots.
    """

    def _maybeCheckpointState(self, accuracy: int) -> bool:
        if not self.has_valid_calibration or self.is_calibrating or self.sensor is None:
            return False

        if int(accuracy) < MIN_CHECKPOINT_ACCURACY:
            return False

        now = monotonic()
        if (
            self._last_state_save_time is not None
            and (now - self._last_state_save_time) < STATE_CHECKPOINT_INTERVAL_SECONDS
        ):
            return False

        if (
            self._last_checkpoint_attempt_time is not None
            and (now - self._last_checkpoint_attempt_time) < STATE_CHECKPOINT_RETRY_SECONDS
        ):
            return False

        self._last_checkpoint_attempt_time = now
        return self._checkpointStateNow(now=now, reason="periodic")

    def _checkpointStateNow(self, *, now: float | None = None, reason: str) -> bool:
        sensor = self.sensor
        if sensor is None:
            return False

        try:
            if self.sensor_lock is not None:
                with self.sensor_lock:
                    state_int = sensor.get_bsec_state()
            else:
                state_int = sensor.get_bsec_state()
        except Exception as e:
            logging.warning("Failed to read BSEC state during %s checkpoint: %s", reason, e)
            return False

        saved = self._saveState(state_int)
        if saved:
            self._last_state_save_time = monotonic() if now is None else now
        return saved

    def _close_i2c_handle(self, sensor: Any) -> None:
        if sensor is None:
            return
        close_i2c = getattr(sensor, "close_i2c", None)
        if callable(close_i2c):
            try:
                close_i2c()
            except Exception as e:
                logging.warning("Failed to close BME688 I2C handle: %s", e)

    def _closeSensor(self) -> None:
        sensor_lock = self.sensor_lock
        if sensor_lock is not None:
            with sensor_lock:
                sensor = self.sensor
                self.sensor = None
                self._close_i2c_handle(sensor)
        else:
            sensor = self.sensor
            self.sensor = None
            self._close_i2c_handle(sensor)

    """
    Shutdown the process
    """

    def kill(self):
        if self.is_calibrating:
            self.is_calibrating = False
            if self.calibration_wakeup is not None:
                self.calibration_wakeup.set()

        worker = self.calibration_thread
        if worker is not None and worker.is_alive():
            worker.join(timeout=1.0)

        if (
            self.sensor is not None
            and self.initialized
            and self.has_valid_calibration
            and not self._calibrationWorkerActive()
            and self.data["iaq_accuracy"].value >= MIN_CHECKPOINT_ACCURACY
        ):
            self._checkpointStateNow(reason="shutdown")

        reporter = self.tag_reporter
        accuracy_reporter = self.accuracy_reporter
        self.tag_reporter = None
        self.accuracy_reporter = None
        self._closeSensor()

        if reporter is not None:
            try:
                reporter.close()
            except Exception as e:
                logging.error(f"Calibration state reporter did not shut down: {e}")

        if accuracy_reporter is not None:
            try:
                accuracy_reporter.close()
            except Exception as e:
                logging.error(f"IAQ accuracy reporter did not shut down: {e}")

    """
    Read the calibration curve for the BME688 sensor
    This calibration curve should be generated during bin calibration
    """

    def _get_state_path(self, state_file_name: str) -> Path:
        return Path("/firmware/data").joinpath(state_file_name)

    def _readState(self, state_file_name: str) -> list[int] | None:
        state_path = self._get_state_path(state_file_name)

        if not state_path.is_file():
            # Failed to load calibration curve
            return None

        try:
            with open(state_path) as state_file:
                # strip the brackets [.....]
                state_str = state_file.read().strip()[1:-1]
                # split on delimiter ,
                state_list = state_str.split(",")
                return [int(x) for x in state_list]
        except (OSError, ValueError) as e:
            # Keep the file for diagnosis and treat the sensor as uncalibrated.
            logging.error(f"BME688 calibration curve is unreadable: {e}")
            return None

    """
    Persist a completed calibration curve through a temporary file, fsync, and
    atomic replace, keeping the previous valid curve when the write fails.
    """

    def _saveState(self, state_int: list[int]) -> bool:
        state_path = self._get_state_path(self.calibration_file)

        if not isinstance(state_int, (list, tuple)) or len(state_int) != BSEC_STATE_BLOB_LENGTH:
            logging.error("BSEC returned an unexpected calibration curve. Not saving.")
            return False

        try:
            atomic_write_text(
                state_path,
                str(list(state_int)),
                prefix=f"{state_path.name}.{os.getpid()}.",
            )
        except Exception as e:
            logging.error(f"Failed to save the BME688 calibration curve: {e}")
            return False

        self.has_valid_calibration = True
        logging.info(f"Calibration curve saved to {state_path}")
        return True
