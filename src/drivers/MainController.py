"""
Will Richards, Oregon State University, 2024

Provides the top level of the whole system so individual components can be utilized individually without needing to give them their own thread via the DriverManager
"""

import json
import os
import signal
import threading
import time
import uuid
import logging
from multiprocessing import Pipe, Queue

from drivers.BalenaTagReporter import BalenaTagReporter, SERIAL_TAG_KEY
from drivers.DriverManager import DriverManager
from drivers.NetworkDriver import BluetoothDriver, WiFiManager
from drivers.sensors.AsyncPublisher import AsyncPublisher
from drivers.sensors.BME688 import BME688
from drivers.sensors.LEDDriver import LEDDriver
from drivers.sensors.LidSwitch import LidSwitch
from drivers.sensors.MLX90640 import MLX90640

# Sensor Drivers
from drivers.sensors.NAU7802 import NAU7802
from drivers.sensors.RealsenseCamera import RealsenseCam
from drivers.sensors.SoundController import SoundController

# Additional Helper Methods
from helpers import CalibrationLoader, Logging, read_cpu_serial
from helpers.audio_dsp import TARGET_SAMPLE_RATE

_PLACEHOLDER_SERIALS = frozenset({"", "0000000000000000", "ERROR000000000"})
CAMERA_LED_READY_TIMEOUT_SECONDS = 1.0
CAMERA_LED_READY_POLL_SECONDS = 0.02
REQUIRED_REALSENSE_KEYS = frozenset({"topologyMap", "depthImage", "colorImage"})
REQUIRED_MLX_KEYS = frozenset({"heatmapImage"})


def _is_valid_serial(serial: str | None) -> bool:
    if not isinstance(serial, str):
        return False
    candidate = serial.strip()
    if not candidate or candidate in _PLACEHOLDER_SERIALS:
        return False
    if candidate.upper().startswith("ERROR"):
        return False
    if set(candidate) == {"0"}:
        return False
    return True


def _validate_capture_result(
    result: object, required_keys: frozenset[str]
) -> str | None:
    """Return an error description if a capture pipe payload is invalid, else None."""
    if not isinstance(result, dict):
        return f"unexpected payload {result!r}"
    if "error" in result:
        return str(result["error"])
    missing = sorted(key for key in required_keys if key not in result)
    if missing:
        return f"missing keys: {', '.join(missing)}"
    invalid = sorted(
        key
        for key in required_keys
        if not isinstance(result[key], str) or not result[key].strip()
    )
    if invalid:
        return f"invalid file paths for keys: {', '.join(invalid)}"
    return None


class MainController:
    """
    Create a new instance of our main controlller
    """

    def __init__(self) -> None:
        self.is_initialized = False
        self._manual_scan_requested = False
        self.serial_reporter: BalenaTagReporter | None = None
        calibration = CalibrationLoader("CalibrationDetails.json")

        if not os.path.exists("../data/"):
            os.mkdir("../data/")

        # Create pipes for camera drivers that write media files, and a non-blocking
        # queue for SoundController's in-memory speech audio buffer.
        self.soundControllerQueue = Queue()
        self.realsenseControllerConenction, realsenseControllerConenction = Pipe()
        self.mlxControllerConenction, mlxControllerConenction = Pipe()

        # Queue of data that needs to be published to the server
        self.publisherQueue = Queue()
        self.pretranscribeQueue = Queue()

        self.isMuted = False
        self.loadConfig()
        self.isBootFromUpdate = os.path.exists("../data/updated.txt")
        if self.isBootFromUpdate:
            os.remove("../data/updated.txt")
        print(self.isBootFromUpdate)

        # Create a manager device passing the NAU7802 in as well as a generic TestDriver that just adds two numbers
        self.manager = DriverManager(
            LEDDriver(self.isBootFromUpdate),
            NAU7802(calibration.get("NAU7802_CALIBRATION_FACTOR")),
            BME688(),
            MLX90640(mlxControllerConenction),
            LidSwitch(),
            RealsenseCam(realsenseControllerConenction),
            SoundController(self.soundControllerQueue, self.isMuted),
            AsyncPublisher(
                self.publisherQueue, pretranscribeQueue=self.pretranscribeQueue
            ),
            BluetoothDriver(self.isMuted),
        )

        self.wifiManager = WiFiManager()

        # Preform the device setup
        self.initialSetup()
        self._publishSerialTag()

        # After we have initialzied all the proccesses we want to flash green to signifiy we are done
        if self.manager.allProcsInitialized and not self.isBootFromUpdate:
            self.manager.setEvent("LEDDriver.DONE")
            time.sleep(2)
            self.manager.setEvent("LEDDriver.NONE")
        elif not self.isBootFromUpdate:
            self.manager.setEvent("LEDDriver.ERROR")
            time.sleep(2)
            self.manager.setEvent("LEDDriver.NONE")

        # TODO: Check that sensors have successfully calibrated at startup time
        if not self.manager.isBMECalibrated:
            # TODO: Fork a new job for burn-in curve, set timer to re-start BME688 sensor
            logging.error(
                "No BME688 sensor calibration curve found. Triggering 24hr burn-in"
            )
            self.manager.setEvent("BME688.CALIBRATE")

        # First-time setup weight
        self.initialWeight = self.manager.getData()["NAU7802"]["data"]["weight"].value
        self.startingWeight = (
            self.manager.getData()["NAU7802"]["data"]["weight"].value
            - self.initialWeight
        )
        self._registerSignalHandlers()
        self.is_initialized = True

    def _registerSignalHandlers(self) -> None:
        if not hasattr(signal, "SIGUSR1"):
            return
        if threading.current_thread() is not threading.main_thread():
            return
        try:
            signal.signal(signal.SIGUSR1, self._handleSigusr1)
        except Exception as exc:
            logging.warning("Unable to register SIGUSR1 scan trigger handler: %s", exc)

    def _handleSigusr1(self, _signum, _frame) -> None:
        self._manual_scan_requested = True

    """
    Handles the initial power on setup ensuring WiFi is connected and the bluetooth controller is running
    """

    def initialSetup(self):
        # Tell the user that bluetooth services have been enabled for the next 5 minutes
        if not self.isMuted and not self.isBootFromUpdate:
            self.manager.setEvent("SoundController.WAIT_FOR_BLUETOOTH")
            while self.manager.getEvent("SoundController.WAIT_FOR_BLUETOOTH"):
                time.sleep(0.1)

        # Inform the user the WiFi is not connected and check once every 20 seconds, wait until we are connected to WiFi
        wifiState = self.wifiManager.checkConnection()
        if (
            not bool(wifiState["internet_access"])
            and not self.isMuted
            and not self.isBootFromUpdate
        ):
            self.manager.setEvent("SoundController.NO_WIFI")
            while self.manager.getEvent("SoundController.NO_WIFI"):
                time.sleep(0.1)

        # Retry to connect to wifi 4 times
        wifiRetries = 0
        try:
            while wifiRetries < 4:
                wifiState = self.wifiManager.checkConnection()
                if bool(wifiState["internet_access"]):
                    break
                time.sleep(5)
                wifiRetries += 1
        except KeyboardInterrupt:
            pass

        if (
            not self.isMuted
            and not self.isBootFromUpdate
            and bool(wifiState["internet_access"])
        ):
            self.manager.setEvent("SoundController.CONNECTED_TO_WIFI")
            while self.manager.getEvent("SoundController.CONNECTED_TO_WIFI"):
                time.sleep(0.1)

        hadToWaitForClose = False
        # Check if the lid is open before taring and if so then yell at the user
        while self.manager.getData()["LidSwitch"]["data"]["Lid_State"].value == 1:
            hadToWaitForClose = True
            self.manager.setEvent("SoundController.CLOSE_LID_TO_TARE")
            while self.manager.getEvent("SoundController.CLOSE_LID_TO_TARE"):
                time.sleep(0.1)
            time.sleep(1)

        # If we did have to wait for the lid to close we need to just wait a while before we tare
        if hadToWaitForClose:
            time.sleep(6)

        self.manager.clearEvent("LidSwitch.LID_CLOSED")

        # Set a lid tare event
        self.manager.setEvent("NAU7802.TARE")
        while self.manager.getEvent("NAU7802.TARE"):
            time.sleep(1.0)

        self.manager.clearAllEvents()

    """
    Handles events that need to be checked quickly in the main loop
    """

    def handleCallbacks(self):
        # Check the state of the LidSwitch or an authorized local SIGUSR1 scan trigger.
        lid_closed = self.manager.getEvent("LidSwitch.LID_CLOSED")
        manual_scan = getattr(self, "_manual_scan_requested", False)
        if (lid_closed or manual_scan) and self.is_initialized:
            if manual_scan:
                self._manual_scan_requested = False
                logging.info("Manual SIGUSR1 scan trigger received")
            if lid_closed:
                print("Lid closed event")
                time.sleep(0.25)
            self.collectData()

            # After the last sample is done being collected we want to get the current weight
            self.startingWeight = self.manager.getData()["NAU7802"]["data"][
                "weight"
            ].value
            if lid_closed:
                self.manager.clearEvent("LidSwitch.LID_CLOSED")

        # If at any point we have lost our WiFi connection we want to tell the user that
        if (
            self.manager.getEvent("BluetoothDriver.LOST_WIFI_CONNECTION")
            and not self.isMuted
        ):
            self.manager.setEvent("SoundController.NO_WIFI")
            self.manager.clearEvent("BluetoothDriver.LOST_WIFI_CONNECTION")

        # If at any point we have lost our WiFi connection we want to tell the user that
        if (
            self.manager.getEvent("BluetoothDriver.GOT_WIFI_CONNECTION")
            and not self.isMuted
        ):
            self.manager.setEvent("SoundController.CONNECTED_TO_WIFI")
            self.manager.clearEvent("BluetoothDriver.GOT_WIFI_CONNECTION")

        if (
            self.manager.getEvent("BluetoothDriver.BLUETOOTH_STOPPED")
            and not self.isMuted
        ):
            self.manager.setEvent("SoundController.BLUETOOTH_STOPPED")
            self.manager.clearEvent("BluetoothDriver.BLUETOOTH_STOPPED")

        # If our bluetooth driver is requesting a mute than we want to check the last muted state to see if we should play the audio
        if (
            bool(self.manager.getData()["BluetoothDriver"]["data"]["muted"].value)
            and not self.isMuted
        ):
            self.manager.setEvent("SoundController.MUTED")
            self.isMuted = True
            self.updateConfig()
        elif (
            not bool(self.manager.getData()["BluetoothDriver"]["data"]["muted"].value)
            and self.isMuted
        ):
            self.manager.setEvent("SoundController.UNMUTED")
            self.isMuted = False
            self.updateConfig()

    def _waitForCameraLeds(self, timeout_s: float | None = None) -> bool:
        if timeout_s is None:
            timeout_s = CAMERA_LED_READY_TIMEOUT_SECONDS
        self.manager.clearEvent("LEDDriver.CAMERA_READY")
        self.manager.setEvent("LEDDriver.CAMERA")
        deadline = time.monotonic() + max(0.0, timeout_s)
        while not self.manager.getEvent("LEDDriver.CAMERA_READY"):
            if time.monotonic() >= deadline:
                logging.warning(
                    "Timed out waiting for LEDDriver.CAMERA_READY; proceeding with capture"
                )
                return False
            time.sleep(CAMERA_LED_READY_POLL_SECONDS)
        return True

    def _cleanupPartialCaptureFiles(self, *result_dicts) -> None:
        for result in result_dicts:
            if not isinstance(result, dict):
                continue
            for key, path in result.items():
                if key == "error" or not isinstance(path, str) or not path:
                    continue
                try:
                    os.remove(path)
                except OSError:
                    pass

    """
    Collect a sample from all of the sensors on the device
    """

    def collectData(self) -> bool:
        fileNames = {}

        # Start recording the user annotation
        self.manager.setEvent("SoundController.RECORD")

        # Turn on white camera LEDs and wait for explicit LEDDriver acknowledgement
        # before triggering capture.
        self._waitForCameraLeds()
        self.manager.setEvent("Realsense.CAPTURE")
        self.manager.setEvent("MLX90640.CAPTURE")

        # Wait for cameras and audio recording to finish. Turn off the high-power white
        # camera LEDs as soon as both cameras finish instead of waiting up to 8s for audio.
        cameras_finished = False
        while (
            self.manager.getEvent("Realsense.CAPTURE")
            or self.manager.getEvent("MLX90640.CAPTURE")
            or self.manager.getEvent("SoundController.RECORD")
        ):
            if (
                not cameras_finished
                and not self.manager.getEvent("Realsense.CAPTURE")
                and not self.manager.getEvent("MLX90640.CAPTURE")
            ):
                self.manager.setEvent("LEDDriver.PROCESSING")
                cameras_finished = True
            time.sleep(0.2)

        # Grab captured in-memory speech audio plus visual/spatial file dictionaries
        sound_result = self.soundControllerQueue.get()
        realsense_files = self.realsenseControllerConenction.recv()
        mlx_files = self.mlxControllerConenction.recv()

        for source_name, result, required_keys in (
            ("RealSense", realsense_files, REQUIRED_REALSENSE_KEYS),
            ("MLX90640", mlx_files, REQUIRED_MLX_KEYS),
        ):
            error = _validate_capture_result(result, required_keys)
            if error is not None:
                logging.error(
                    "Aborting scan upload because %s capture failed: %s",
                    source_name,
                    error,
                )
                self.manager.setEvent("SoundController.STOP_RECORDING")
                self._cleanupPartialCaptureFiles(realsense_files, mlx_files)
                self.manager.setEvent("LEDDriver.ERROR")
                time.sleep(2)
                self.manager.setEvent("LEDDriver.NONE")
                return False

        fileNames.update(realsense_files)
        fileNames.update(mlx_files)

        # Ensure LEDs are in PROCESSING mode before load-cell settling and publishing.
        if not cameras_finished:
            self.manager.setEvent("LEDDriver.PROCESSING")

        # Mint the scan UUID now and start local ASR while waiting for load-cell debounce.
        uid = str(uuid.uuid4())
        pretranscribe_queue = getattr(self, "pretranscribeQueue", None)
        audio = sound_result.get("audio") if isinstance(sound_result, dict) else None
        sample_rate = (
            int(sound_result.get("sample_rate", TARGET_SAMPLE_RATE))
            if isinstance(sound_result, dict)
            else TARGET_SAMPLE_RATE
        )
        if (
            pretranscribe_queue is not None
            and audio is not None
            and getattr(audio, "size", 0) > 0
        ):
            pretranscribe_queue.put((uid, audio, sample_rate))

        # Add the most recent batch of data to the publishing queue

        self.manager.setEvent("SoundController.STOP_RECORDING")

        # Wait for debounce time for load cell
        time.sleep(6)
        data = self.manager.getData()
        data["NAU7802"]["data"]["weight_delta"].value = (
            data["NAU7802"]["data"]["weight"].value - self.startingWeight
        )
        self.publisherQueue.put((uid, fileNames, self.manager.getJSON(), None))
        return True

    def _createSerialReporter(self) -> BalenaTagReporter | None:
        return BalenaTagReporter.from_environment(
            tag_key=SERIAL_TAG_KEY,
            warn_on_missing=False,
        )

    def _readSerial(self) -> str:
        return read_cpu_serial()

    def _publishSerialTag(self) -> None:
        serial = self._readSerial()
        if not _is_valid_serial(serial):
            return

        reporter = self._createSerialReporter()
        self.serial_reporter = reporter
        if reporter is None:
            return

        try:
            reporter.set_state(serial.strip())
        except Exception as e:
            logging.error(
                f"Unexpected error while reporting device serial tag: {type(e).__name__}"
            )

    """
    Shutdown device connected via the DriverManager
    """

    def kill(self):
        reporter = getattr(self, "serial_reporter", None)
        self.serial_reporter = None
        if reporter is not None:
            try:
                reporter.close()
            except Exception as e:
                logging.error(f"Device serial reporter did not shut down: {e}")

        manager = getattr(self, "manager", None)
        if manager is not None:
            manager.kill()

    def updateConfig(self):
        with open("../data/config.json", "w") as outFile:
            output = {"muted": self.isMuted}
            json.dump(output, outFile)

    def loadConfig(self):
        if os.path.exists("../data/config.json"):
            with open("../data/config.json", "r") as inFile:
                data = json.load(inFile)
                self.isMuted = bool(data["muted"])
