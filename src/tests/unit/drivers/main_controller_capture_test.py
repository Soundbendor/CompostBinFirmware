"""Unit tests for MainController.collectData() LED handshake and RealSense failure handling."""

import importlib
import sys
from multiprocessing import Pipe, Queue, Value
from types import ModuleType
from typing import Any
from unittest.mock import patch

import numpy as np


def _load_main_controller_module():
    bme68x_mod: Any = ModuleType("bme68x")
    bme68x_constants_mod: Any = ModuleType("bme68xConstants")
    bsec_constants_mod: Any = ModuleType("bsecConstants")
    bme68x_mod.BME68X = object
    bme68x_constants_mod.BME68X_ENABLE = 1
    bme68x_constants_mod.BME68X_PARALLEL_MODE = 2
    bsec_constants_mod.BSEC_SAMPLE_RATE_LP = 0.33333
    stubs: dict[str, ModuleType] = {
        "bme68x": bme68x_mod,
        "bme68xConstants": bme68x_constants_mod,
        "bsecConstants": bsec_constants_mod,
        "pyrealsense2": ModuleType("pyrealsense2"),
    }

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
            "BluetoothDriver": {
                "data": {
                    "muted": Value("i", 0),
                }
            },
        }

    def getData(self):  # noqa: N802
        return self._data

    def getJSON(self):  # noqa: N802
        return {
            "NAU7802": {
                "data": {
                    "weight": self._data["NAU7802"]["data"]["weight"].value,
                    "weight_delta": self._data["NAU7802"]["data"]["weight_delta"].value,
                }
            },
        }

    def setEvent(self, name: str):  # noqa: N802
        self.events_set.append(name)
        self._active_events.add(name)
        if name == "LEDDriver.CAMERA" and self.auto_ack_camera_ready:
            self._active_events.add("LEDDriver.CAMERA_READY")
        if name in ("Realsense.CAPTURE", "MLX90640.CAPTURE", "SoundController.RECORD"):
            # Simulate immediate completion so collectData() proceeds to Pipe.recv().
            self._active_events.discard(name)

    def clearEvent(self, name: str):  # noqa: N802
        self.events_cleared.append(name)
        self._active_events.discard(name)

    def getEvent(self, name: str) -> bool:  # noqa: N802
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

    with (
        patch.object(module, "CAMERA_LED_READY_TIMEOUT_SECONDS", 0.0),
        patch.object(module.time, "sleep"),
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
    assert module._validate_capture_result({}, required) == "missing keys: heatmapImage"
    assert "invalid file paths" in module._validate_capture_result(
        {"heatmapImage": "   "}, required
    )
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
            pretranscribe_seen_before_sleep.append(controller.pretranscribeQueue.get(timeout=1.0))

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


def test_initial_setup_does_not_tare_on_boot():
    module = _load_main_controller_module()
    controller, _, _, _ = _build_controller(module, auto_ack_camera_ready=True)
    controller.isMuted = True
    controller.isBootFromUpdate = False
    controller.wifiManager = type(
        "FakeWifi", (), {"checkConnection": lambda self: {"internet_access": True}}
    )()

    cleared_all = []
    controller.manager.clearAllEvents = lambda: cleared_all.append(True)

    with patch.object(module.time, "sleep"):
        controller.initialSetup()

    assert "NAU7802.TARE" not in controller.manager.events_set
    assert cleared_all == [True]


def test_collect_data_waits_for_settled_flag_and_uses_single_atomic_snapshot():
    module = _load_main_controller_module()
    controller, sound_queue, realsense_child, mlx_child = _build_controller(
        module, auto_ack_camera_ready=True
    )
    controller.manager._data["NAU7802"]["data"]["settled"] = Value("i", 0)
    controller.manager._data["NAU7802"]["data"]["weight_stddev"] = Value("d", 0.4)

    sound_queue.put({"audio": np.zeros(0, dtype=np.float32), "sample_rate": 16000})
    realsense_child.send(
        {
            "topologyMap": "../data/depth.ply",
            "depthImage": "../data/depth.jpg",
            "colorImage": "../data/color.jpg",
        }
    )
    mlx_child.send({"heatmapImage": "../data/heat.jpg"})

    now = [0.0]

    def fake_monotonic():
        return now[0]

    def fake_sleep(seconds):
        now[0] += seconds
        if now[0] >= 1.5:
            controller.manager._data["NAU7802"]["data"]["weight"].value = 180.0
            controller.manager._data["NAU7802"]["data"]["settled"].value = 1

    # Simulate concurrent weight mutation right inside getJSON() after snapshot
    orig_get_json = controller.manager.getJSON

    def mutating_get_json():
        controller.manager._data["NAU7802"]["data"]["weight"].value = 999.0
        return orig_get_json()

    controller.manager.getJSON = mutating_get_json

    with (
        patch.object(module.time, "monotonic", side_effect=fake_monotonic),
        patch.object(module.time, "sleep", side_effect=fake_sleep),
    ):
        ok = controller.collectData()

    assert ok is True
    assert now[0] < module.LOAD_CELL_SETTLE_TIMEOUT_SECONDS
    _, _, payload_json, _ = controller.publisherQueue.get(timeout=1.0)
    # Single atomic snapshot preserved despite mid-getJSON mutation
    assert payload_json["NAU7802"]["data"]["weight"] == 180.0
    assert payload_json["NAU7802"]["data"]["weight_delta"] == 80.0
    assert controller._lastCapturedWeight == 180.0

    # Mutating the manager's shared JSON dict later must not mutate the queued payload.
    controller.manager._data["NAU7802"]["data"]["weight"].value = -50.0
    controller.manager.getJSON()
    assert payload_json["NAU7802"]["data"]["weight"] == 180.0


def test_wait_for_settled_weight_short_circuits_when_load_cell_unhealthy():
    module = _load_main_controller_module()
    controller, _, _, _ = _build_controller(module, auto_ack_camera_ready=True)
    controller.manager._data["NAU7802"]["data"]["settled"] = Value("i", 0)
    controller.manager._data["NAU7802"]["data"]["healthy"] = Value("i", 0)
    controller.manager._data["NAU7802"]["data"]["weight"].value = 142.5

    sleeps: list[float] = []
    with patch.object(module.time, "sleep", side_effect=sleeps.append):
        weight = controller._waitForSettledWeight()

    assert weight == 142.5
    assert sleeps == []


def test_clamp_baseline_weight_preserves_minor_zero_drift_and_clamps_missing_liner():
    module = _load_main_controller_module()

    assert module._clamp_baseline_weight(265.0) == 265.0
    assert module._clamp_baseline_weight(0.0) == 0.0
    assert module._clamp_baseline_weight(-9.2) == -9.2
    assert module._clamp_baseline_weight(-50.0) == -50.0
    assert module._clamp_baseline_weight(-50.1) == 0.0
    assert module._clamp_baseline_weight(-342.75) == 0.0


def test_handle_callbacks_clamps_missing_liner_baseline_before_next_deposit():
    module = _load_main_controller_module()
    controller, sound_queue, realsense_child, mlx_child = _build_controller(
        module, auto_ack_camera_ready=True
    )
    controller.is_initialized = True
    controller.isMuted = False
    controller.startingWeight = 394.73
    controller.manager._data["NAU7802"]["data"]["settled"] = Value("i", 1)
    controller.manager._data["NAU7802"]["data"]["weight_stddev"] = Value("d", 0.5)

    media_packet = {
        "topologyMap": "../data/depth.ply",
        "depthImage": "../data/depth.jpg",
        "colorImage": "../data/color.jpg",
    }

    # Scan 1: inner bucket/liner removed (-342.75 g) and lid closed.
    controller.manager._data["NAU7802"]["data"]["weight"].value = -342.75
    controller.manager.setEvent("LidSwitch.LID_CLOSED")
    sound_queue.put({"audio": np.zeros(0, dtype=np.float32), "sample_rate": 16000})
    realsense_child.send(dict(media_packet))
    mlx_child.send({"heatmapImage": "../data/heat.jpg"})

    with patch.object(module.time, "sleep"):
        controller.handleCallbacks()

    _, _, first_payload, _ = controller.publisherQueue.get(timeout=1.0)
    assert first_payload["NAU7802"]["data"]["weight"] == -342.75
    assert first_payload["NAU7802"]["data"]["weight_delta"] == -342.75 - 394.73
    assert controller.startingWeight == 0.0

    # Scan 2: inner bucket/liner reinstalled + 265.06 g deposit added before lid close.
    controller.manager._data["NAU7802"]["data"]["weight"].value = 265.06
    controller.manager.setEvent("LidSwitch.LID_CLOSED")
    sound_queue.put({"audio": np.zeros(0, dtype=np.float32), "sample_rate": 16000})
    realsense_child.send(dict(media_packet))
    mlx_child.send({"heatmapImage": "../data/heat.jpg"})

    with patch.object(module.time, "sleep"):
        controller.handleCallbacks()

    _, _, second_payload, _ = controller.publisherQueue.get(timeout=1.0)
    assert second_payload["NAU7802"]["data"]["weight"] == 265.06
    assert second_payload["NAU7802"]["data"]["weight_delta"] == 265.06
    assert controller.startingWeight == 265.06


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
    controller.manager._data["BluetoothDriver"] = {"data": {"muted": Value("i", 1)}}

    collect_calls: list[bool] = []

    def fake_collect_data() -> bool:
        collect_calls.append(True)
        controller._lastCapturedWeight = 125.0
        return True

    controller.collectData = fake_collect_data

    controller._handleSigusr1(None, None)
    assert controller._manual_scan_requested is True

    controller.handleCallbacks()
    assert collect_calls == [True]
    assert controller._manual_scan_requested is False
    assert controller.startingWeight == 125.0
