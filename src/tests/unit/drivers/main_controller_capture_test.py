"""Unit tests for MainController.collectData() LED handshake and RealSense failure handling."""

import importlib
from multiprocessing import Pipe, Queue, Value
import sys
from types import ModuleType
from unittest.mock import patch

import numpy as np


def _load_main_controller_module():
    stubs = {
        "bme68x": ModuleType("bme68x"),
        "bme68xConstants": ModuleType("bme68xConstants"),
        "bsecConstants": ModuleType("bsecConstants"),
        "pyrealsense2": ModuleType("pyrealsense2"),
        "PyNAU7802": ModuleType("PyNAU7802"),
    }
    stubs["bme68x"].BME68X = object
    stubs["bme68xConstants"].BME68X_ENABLE = 1
    stubs["bme68xConstants"].BME68X_PARALLEL_MODE = 2
    stubs["bsecConstants"].BSEC_SAMPLE_RATE_LP = 0.33333

    previous = {name: sys.modules.get(name) for name in stubs}
    for name, mod in stubs.items():
        sys.modules[name] = mod
    try:
        sys.modules.pop("drivers.MainController", None)
        return importlib.import_module("drivers.MainController")
    finally:
        for name, prev in previous.items():
            if prev is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = prev


class FakeManager:
    def __init__(self, *, auto_ack_camera_ready: bool = True):
        self.auto_ack_camera_ready = auto_ack_camera_ready
        self.events_set: list[str] = []
        self.events_cleared: list[str] = []
        self._active_events: set[str] = set()
        self._data = {
            "NAU7802": {
                "data": {
                    "weight": Value("d", 125.0),
                    "weight_delta": Value("d", 0.0),
                }
            },
        }

    def getData(self):
        return self._data

    def getJSON(self):
        return {
            "NAU7802": {
                "data": {
                    "weight": self._data["NAU7802"]["data"]["weight"].value,
                    "weight_delta": self._data["NAU7802"]["data"]["weight_delta"].value,
                }
            },
        }

    def setEvent(self, name: str):
        self.events_set.append(name)
        self._active_events.add(name)
        if name == "LEDDriver.CAMERA" and self.auto_ack_camera_ready:
            self._active_events.add("LEDDriver.CAMERA_READY")
        if name in ("Realsense.CAPTURE", "MLX90640.CAPTURE", "SoundController.RECORD"):
            # Simulate immediate completion so collectData() proceeds to Pipe.recv().
            self._active_events.discard(name)

    def clearEvent(self, name: str):
        self.events_cleared.append(name)
        self._active_events.discard(name)

    def getEvent(self, name: str) -> bool:
        return name in self._active_events


def _build_controller(module, *, auto_ack_camera_ready: bool = True):
    controller = module.MainController.__new__(module.MainController)
    controller.manager = FakeManager(auto_ack_camera_ready=auto_ack_camera_ready)
    controller.startingWeight = 100.0
    controller.publisherQueue = Queue()
    controller.pretranscribeQueue = Queue()

    controller.soundControllerQueue = Queue()
    controller.realsenseControllerConenction, realsense_child = Pipe()
    controller.mlxControllerConenction, mlx_child = Pipe()
    return controller, controller.soundControllerQueue, realsense_child, mlx_child


def test_collect_data_waits_for_camera_ready_and_enqueues_on_success():
    module = _load_main_controller_module()
    controller, sound_queue, realsense_child, mlx_child = _build_controller(
        module, auto_ack_camera_ready=True
    )

    sample_audio = np.ones(1600, dtype=np.float32) * 0.1
    sound_queue.put({"audio": sample_audio, "sample_rate": 16000})
    realsense_child.send(
        {
            "topologyMap": "../data/depth.ply",
            "depthImage": "../data/depth.jpg",
            "colorImage": "../data/color.jpg",
        }
    )
    mlx_child.send({"heatmapImage": "../data/heat.jpg"})

    with patch.object(module.time, "sleep"):
        ok = controller.collectData()

    assert ok is True
    assert "LEDDriver.CAMERA_READY" in controller.manager.events_cleared
    assert controller.manager.events_set.index(
        "LEDDriver.CAMERA"
    ) < controller.manager.events_set.index("Realsense.CAPTURE")

    uid, file_names, payload_json, audio_payload = controller.publisherQueue.get(timeout=1.0)
    assert uid
    assert audio_payload is None
    assert set(file_names) == {
        "topologyMap",
        "depthImage",
        "colorImage",
        "heatmapImage",
    }
    assert "voiceRecording" not in file_names
    assert payload_json["NAU7802"]["data"]["weight_delta"] == 25.0


def test_collect_data_proceeds_after_camera_ready_timeout():
    module = _load_main_controller_module()
    controller, sound_queue, realsense_child, mlx_child = _build_controller(
        module, auto_ack_camera_ready=False
    )

    sound_queue.put({"audio": np.zeros(0, dtype=np.float32), "sample_rate": 16000})
    realsense_child.send(
        {
            "topologyMap": "../data/depth.ply",
            "depthImage": "../data/depth.jpg",
            "colorImage": "../data/color.jpg",
        }
    )
    mlx_child.send({"heatmapImage": "../data/heat.jpg"})

    with patch.object(module, "CAMERA_LED_READY_TIMEOUT_SECONDS", 0.0), patch.object(
        module.time, "sleep"
    ):
        ok = controller.collectData()

    assert ok is True
    assert "Realsense.CAPTURE" in controller.manager.events_set
    uid, file_names, _, _ = controller.publisherQueue.get(timeout=1.0)
    assert uid
    assert "colorImage" in file_names
    assert "voiceRecording" not in file_names
    # Silent empty array skips pre-transcription dispatch completely.
    assert controller.pretranscribeQueue.empty()


def test_collect_data_aborts_cleanly_and_cleans_partial_files_on_realsense_error(tmp_path):
    module = _load_main_controller_module()
    controller, sound_queue, realsense_child, mlx_child = _build_controller(
        module, auto_ack_camera_ready=True
    )

    heat_file = tmp_path / "heat.jpg"
    heat_file.write_bytes(b"jpg")

    sound_queue.put({"audio": np.ones(160, dtype=np.float32), "sample_rate": 16000})
    realsense_child.send({"error": "D401 wedged"})
    mlx_child.send({"heatmapImage": str(heat_file)})

    with patch.object(module.time, "sleep"):
        ok = controller.collectData()

    assert ok is False
    assert not heat_file.exists()
    assert sound_queue.empty()
    assert not controller.mlxControllerConenction.poll()
    assert "LEDDriver.ERROR" in controller.manager.events_set
    assert "LEDDriver.NONE" in controller.manager.events_set
    assert controller.publisherQueue.empty()


def test_collect_data_aborts_cleanly_and_cleans_partial_files_on_mlx_error(tmp_path):
    module = _load_main_controller_module()
    controller, sound_queue, realsense_child, mlx_child = _build_controller(
        module, auto_ack_camera_ready=True
    )

    color_file = tmp_path / "color.jpg"
    depth_file = tmp_path / "depth.jpg"
    ply_file = tmp_path / "depth.ply"
    for f in (color_file, depth_file, ply_file):
        f.write_bytes(b"synthetic")

    sound_queue.put({"audio": np.ones(160, dtype=np.float32), "sample_rate": 16000})
    realsense_child.send(
        {
            "topologyMap": str(ply_file),
            "depthImage": str(depth_file),
            "colorImage": str(color_file),
        }
    )
    mlx_child.send({"error": "MLX90640 capture failed after 3 attempts: I2C NACK"})

    with patch.object(module.time, "sleep"):
        ok = controller.collectData()

    assert ok is False
    for f in (color_file, depth_file, ply_file):
        assert not f.exists()
    assert sound_queue.empty()
    assert not controller.realsenseControllerConenction.poll()
    assert not controller.mlxControllerConenction.poll()
    assert "LEDDriver.ERROR" in controller.manager.events_set
    assert "LEDDriver.NONE" in controller.manager.events_set
    assert controller.publisherQueue.empty()


def test_validate_capture_result_checks_type_error_missing_and_invalid_paths():
    module = _load_main_controller_module()
    required = module.REQUIRED_MLX_KEYS

    assert module._validate_capture_result({"heatmapImage": "../data/h.jpg"}, required) is None
    assert "unexpected payload" in module._validate_capture_result("bad", required)
    assert module._validate_capture_result({"error": "I2C NACK"}, required) == "I2C NACK"
    assert "missing keys: heatmapImage" == module._validate_capture_result({}, required)
    assert "invalid file paths" in module._validate_capture_result({"heatmapImage": "   "}, required)
    assert "invalid file paths" in module._validate_capture_result({"heatmapImage": None}, required)


def test_collect_data_dispatches_pretranscription_before_load_cell_debounce():
    module = _load_main_controller_module()
    controller, sound_queue, realsense_child, mlx_child = _build_controller(
        module, auto_ack_camera_ready=True
    )

    sample_audio = np.linspace(-0.2, 0.2, 800, dtype=np.float32)
    sound_queue.put({"audio": sample_audio, "sample_rate": 16000})
    realsense_child.send(
        {
            "topologyMap": "../data/depth.ply",
            "depthImage": "../data/depth.jpg",
            "colorImage": "../data/color.jpg",
        }
    )
    mlx_child.send({"heatmapImage": "../data/heat.jpg"})

    pretranscribe_seen_before_sleep = []

    def fake_sleep(seconds):
        if seconds == 6:
            pretranscribe_seen_before_sleep.append(
                controller.pretranscribeQueue.get(timeout=1.0)
            )

    with patch.object(module.time, "sleep", side_effect=fake_sleep):
        ok = controller.collectData()

    assert ok is True
    assert len(pretranscribe_seen_before_sleep) == 1
    pre_uid, pre_audio, pre_sr = pretranscribe_seen_before_sleep[0]
    assert pre_sr == 16000
    assert np.array_equal(pre_audio, sample_audio)

    pub_uid, _, _, _ = controller.publisherQueue.get(timeout=1.0)
    assert pub_uid == pre_uid


def test_collect_data_does_not_dispatch_pretranscription_on_camera_error(tmp_path):
    module = _load_main_controller_module()
    controller, sound_queue, realsense_child, mlx_child = _build_controller(
        module, auto_ack_camera_ready=True
    )

    heat_file = tmp_path / "heat.jpg"
    heat_file.write_bytes(b"jpg")

    sound_queue.put({"audio": np.ones(160, dtype=np.float32), "sample_rate": 16000})
    realsense_child.send({"error": "RealSense timeout"})
    mlx_child.send({"heatmapImage": str(heat_file)})

    with patch.object(module.time, "sleep"):
        ok = controller.collectData()

    assert ok is False
    assert controller.pretranscribeQueue.empty()


def test_collect_data_turns_off_white_camera_leds_before_audio_recording_finishes():
    module = _load_main_controller_module()
    controller, sound_queue, realsense_child, mlx_child = _build_controller(
        module, auto_ack_camera_ready=True
    )

    # Keep SoundController.RECORD active for 2 poll iterations while cameras finish immediately.
    original_set_event = controller.manager.setEvent
    record_polls_remaining = [2]

    def delayed_record_set_event(name: str):
        original_set_event(name)
        if name == "SoundController.RECORD":
            controller.manager._active_events.add("SoundController.RECORD")

    original_get_event = controller.manager.getEvent
    events_seen_while_recording: list[str] = []

    def tracking_get_event(name: str) -> bool:
        if name == "SoundController.RECORD" and record_polls_remaining[0] > 0:
            if "LEDDriver.PROCESSING" in controller.manager.events_set:
                events_seen_while_recording.append("LEDDriver.PROCESSING")
            record_polls_remaining[0] -= 1
            if record_polls_remaining[0] == 0:
                controller.manager._active_events.discard("SoundController.RECORD")
            return True
        return original_get_event(name)

    controller.manager.setEvent = delayed_record_set_event
    controller.manager.getEvent = tracking_get_event

    sound_queue.put({"audio": np.zeros(0, dtype=np.float32), "sample_rate": 16000})
    realsense_child.send(
        {
            "topologyMap": "../data/depth.ply",
            "depthImage": "../data/depth.jpg",
            "colorImage": "../data/color.jpg",
        }
    )
    mlx_child.send({"heatmapImage": "../data/heat.jpg"})

    with patch.object(module.time, "sleep"):
        ok = controller.collectData()

    assert ok is True
    assert "LEDDriver.PROCESSING" in events_seen_while_recording
    # LEDDriver.PROCESSING should only be set once per scan.
    assert controller.manager.events_set.count("LEDDriver.PROCESSING") == 1


def test_sigusr1_flag_triggers_collect_data_in_handle_callbacks():
    module = _load_main_controller_module()
    controller, _, _, _ = _build_controller(module, auto_ack_camera_ready=True)
    controller.is_initialized = True
    controller.isMuted = True
    controller._manual_scan_requested = False
    controller.manager._data["BluetoothDriver"] = {
        "data": {"muted": Value("i", 1)}
    }

    collect_calls: list[bool] = []
    controller.collectData = lambda: collect_calls.append(True) or True

    controller._handleSigusr1(None, None)
    assert controller._manual_scan_requested is True

    controller.handleCallbacks()
    assert collect_calls == [True]
    assert controller._manual_scan_requested is False
    assert controller.startingWeight == 125.0
