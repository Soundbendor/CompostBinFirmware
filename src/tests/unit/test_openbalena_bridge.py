"""Unit tests for the OpenBalena RPI_SERIAL tag and scan balena_uuid bridge."""

import importlib
import json
import os
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from drivers.BalenaTagReporter import SERIAL_TAG_KEY
from drivers.DeviceKeyManager import DeviceKeyManager
from helpers import RequestHandler, read_cpu_serial


FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "contracts"


def _load_main_controller_module():
    """Import drivers.MainController on workstations without Pi hardware or native drivers."""
    stub_specs = {
        "drivers.sensors.BME688": ("BME688",),
        "drivers.sensors.LEDDriver": ("LEDDriver",),
        "drivers.sensors.LidSwitch": ("LidSwitch",),
        "drivers.sensors.MLX90640": ("MLX90640",),
        "drivers.sensors.NAU7802": ("NAU7802",),
        "drivers.sensors.RealsenseCamera": ("RealsenseCam",),
        "drivers.sensors.SoundController": ("SoundController",),
    }
    previous = {name: sys.modules.get(name) for name in stub_specs}
    for name, attrs in stub_specs.items():
        mod = ModuleType(name)
        for attr in attrs:
            setattr(mod, attr, MagicMock(name=attr))
        sys.modules[name] = mod
    try:
        sys.modules.pop("drivers.MainController", None)
        return importlib.import_module("drivers.MainController")
    finally:
        for name, mod in previous.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod


class SerialBridgeTests(unittest.TestCase):
    def test_serial_tag_key_contract(self):
        self.assertEqual(SERIAL_TAG_KEY, "RPI_SERIAL")

    def test_read_cpu_serial_parses_cpuinfo_and_handles_fallbacks(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cpuinfo = Path(tmpdir) / "cpuinfo"
            cpuinfo.write_text(
                "processor\t: 0\nHardware\t: BCM2712\nSerial\t\t: 10000000abcdef01\n",
                encoding="utf-8",
            )
            self.assertEqual(read_cpu_serial(str(cpuinfo)), "10000000abcdef01")

            cpuinfo_no_serial = Path(tmpdir) / "cpuinfo_empty"
            cpuinfo_no_serial.write_text("processor\t: 0\n", encoding="utf-8")
            self.assertEqual(read_cpu_serial(str(cpuinfo_no_serial)), "0000000000000000")

            missing_path = Path(tmpdir) / "does_not_exist"
            self.assertEqual(read_cpu_serial(str(missing_path)), "ERROR000000000")

    def test_request_handler_get_serial_uses_read_cpu_serial(self):
        with patch("helpers.read_cpu_serial", return_value="10000000abcdef01") as reader:
            rh = RequestHandler.__new__(RequestHandler)
            self.assertEqual(rh._getSerial(), "10000000abcdef01")
            reader.assert_called_once_with()

    def test_main_controller_init_publishes_rpi_serial_once(self):
        module = _load_main_controller_module()
        fake_reporter = Mock()

        fake_manager = MagicMock()
        fake_manager.allProcsInitialized = True
        fake_manager.isBMECalibrated = True
        fake_manager.getData.return_value = {
            "NAU7802": {"data": {"weight": SimpleNamespace(value=12.5)}},
            "LidSwitch": {"data": {"Lid_State": SimpleNamespace(value=0)}},
        }
        fake_manager.getEvent.return_value = False

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / "data").mkdir()
            src_dir = root / "src"
            src_dir.mkdir()
            prev_cwd = Path.cwd()
            os.chdir(src_dir)
            try:
                with (
                    patch.object(module, "CalibrationLoader") as cal_cls,
                    patch.object(module, "Pipe", side_effect=lambda: (Mock(), Mock())),
                    patch.object(module, "Queue", return_value=Mock()),
                    patch.object(module, "DriverManager", return_value=fake_manager),
                    patch.object(module, "LEDDriver"),
                    patch.object(module, "NAU7802"),
                    patch.object(module, "BME688"),
                    patch.object(module, "MLX90640"),
                    patch.object(module, "LidSwitch"),
                    patch.object(module, "RealsenseCam"),
                    patch.object(module, "SoundController"),
                    patch.object(module, "AsyncPublisher"),
                    patch.object(module, "BluetoothDriver"),
                    patch.object(module, "WiFiManager") as wifi_cls,
                    patch.object(module.time, "sleep"),
                    patch.object(
                        module, "read_cpu_serial", return_value="10000000abcdef01"
                    ),
                    patch.object(
                        module.BalenaTagReporter,
                        "from_environment",
                        return_value=fake_reporter,
                    ) as from_env,
                ):
                    cal_cls.return_value.get.return_value = 1.0
                    wifi_cls.return_value.checkConnection.return_value = {
                        "internet_access": True
                    }

                    controller = module.MainController()
            finally:
                os.chdir(prev_cwd)

        from_env.assert_called_once_with(
            tag_key=SERIAL_TAG_KEY,
            warn_on_missing=False,
        )
        fake_reporter.set_state.assert_called_once_with("10000000abcdef01")
        self.assertIs(controller.serial_reporter, fake_reporter)

    def test_publish_serial_tag_skips_empty_and_placeholder_serials(self):
        module = _load_main_controller_module()

        for invalid in (
            "",
            "   ",
            None,
            "0000000000000000",
            "ERROR000000000",
            "ERROR_UNAVAILABLE",
            "0000",
        ):
            with self.subTest(serial=invalid):
                controller = module.MainController.__new__(module.MainController)
                controller.serial_reporter = None

                with (
                    patch.object(controller, "_readSerial", return_value=invalid),
                    patch.object(module.BalenaTagReporter, "from_environment") as from_env,
                ):
                    controller._publishSerialTag()

                from_env.assert_not_called()
                self.assertIsNone(controller.serial_reporter)

    def test_publish_serial_tag_degrades_cleanly_when_balena_env_missing(self):
        module = _load_main_controller_module()
        controller = module.MainController.__new__(module.MainController)
        controller.serial_reporter = None

        with (
            patch.object(controller, "_readSerial", return_value="10000000abcdef01"),
            patch.object(
                module.BalenaTagReporter, "from_environment", return_value=None
            ) as from_env,
        ):
            controller._publishSerialTag()

        from_env.assert_called_once_with(
            tag_key=SERIAL_TAG_KEY,
            warn_on_missing=False,
        )
        self.assertIsNone(controller.serial_reporter)

    def test_publish_serial_tag_catches_unexpected_set_state_errors(self):
        module = _load_main_controller_module()
        controller = module.MainController.__new__(module.MainController)
        controller.serial_reporter = None
        failing_reporter = Mock()
        failing_reporter.set_state.side_effect = RuntimeError("unexpected failure")

        with (
            patch.object(controller, "_readSerial", return_value="10000000abcdef01"),
            patch.object(
                module.BalenaTagReporter,
                "from_environment",
                return_value=failing_reporter,
            ),
            self.assertLogs(level="ERROR"),
        ):
            controller._publishSerialTag()

        failing_reporter.set_state.assert_called_once_with("10000000abcdef01")
        self.assertIs(controller.serial_reporter, failing_reporter)

    def test_kill_closes_serial_reporter_cleanly_even_on_error(self):
        module = _load_main_controller_module()
        controller = module.MainController.__new__(module.MainController)
        reporter = Mock()
        manager = Mock()
        controller.serial_reporter = reporter
        controller.manager = manager

        controller.kill()

        reporter.close.assert_called_once_with()
        self.assertIsNone(controller.serial_reporter)
        manager.kill.assert_called_once_with()

        # Verify close exceptions never propagate or block manager.kill().
        failing_reporter = Mock()
        failing_reporter.close.side_effect = RuntimeError("join failed")
        manager2 = Mock()
        controller.serial_reporter = failing_reporter
        controller.manager = manager2

        with self.assertLogs(level="ERROR"):
            controller.kill()

        failing_reporter.close.assert_called_once_with()
        self.assertIsNone(controller.serial_reporter)
        manager2.kill.assert_called_once_with()


class ScanPayloadBalenaUuidTests(unittest.TestCase):
    def _build_scan_inputs(self, directory: Path):
        file_names = {
            "colorImage": str(directory / "colorImage_2026-01-02--03-04-05.jpg"),
            "depthImage": str(directory / "depthImage_2026-01-02--03-04-05.jpg"),
            "heatmapImage": str(directory / "heatmap_2026-01-02--03-04-05.jpg"),
            "topologyMap": str(directory / "depth_2026-01-02--03-04-05.ply"),
            "voiceRecording": str(directory / "downsampledAudio_2026-01-02--03-04-05.wav"),
        }
        for path in file_names.values():
            Path(path).write_bytes(b"synthetic")

        sensor_data = {
            "NAU7802": {"data": {"weight": 1250.5, "weight_delta": 42.25}},
            "BME688": {
                "data": {
                    "temperature(c)": 24.5,
                    "pressure(kpa)": 101.325,
                    "humidity(%rh)": 48.5,
                    "iaq": 37.0,
                    "CO2-eq": 612.0,
                    "bVOC-eq": 0.42,
                }
            },
            "SoundController": {"data": {"TranscribedText": "fixture food description"}},
            "DriverManager": {"data": {"userTrigger": True}},
        }
        return file_names, sensor_data

    def _capture_send_payload(self, env: dict[str, str]) -> dict:
        captured = {}

        class FakeResponse:
            status_code = 200
            text = '{"status": true}'

            def json(self):
                return {"status": True}

        class FakeClient:
            def __init__(self, **kwargs):
                captured["client_kwargs"] = kwargs

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def post(self, endpoint, files=None, data=None):
                captured["endpoint"] = endpoint
                captured["data"] = data
                for _, handle in files or []:
                    handle.close()
                return FakeResponse()

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            file_names, sensor_data = self._build_scan_inputs(tmp_path)
            full_env = {
                "ENDPOINT": "api.example.invalid",
                "PORT": "443",
                "FASTAPI_KEY": "fixture-api-key",
                **env,
            }
            with (
                patch.dict(os.environ, full_env, clear=True),
                patch("helpers.read_cpu_serial", return_value="fixture-device-0001"),
                patch("helpers.httpx.Client", FakeClient),
            ):
                manager = DeviceKeyManager(data_dir=str(tmp_path), environ=full_env)
                handler = RequestHandler(dataDir=str(tmp_path), key_manager=manager)
                ok, status_code, _ = handler.sendAPIRequest(file_names, sensor_data)

        self.assertTrue(ok)
        self.assertEqual(status_code, 200)
        return json.loads(captured["data"]["data"])

    def test_send_api_request_includes_balena_uuid_when_set(self):
        payload = self._capture_send_payload(
            {"BALENA_DEVICE_UUID": "  0123456789abcdef0123456789abcdef  "}
        )
        fixture = json.loads(
            (FIXTURES_DIR / "scan_payload.json").read_text(encoding="utf-8")
        )

        self.assertEqual(payload["balena_uuid"], "0123456789abcdef0123456789abcdef")
        self.assertEqual(set(payload.keys()), set(fixture.keys()))
        self.assertEqual(payload, fixture)

    def test_send_api_request_sets_balena_uuid_none_when_unset_or_blank(self):
        payload_unset = self._capture_send_payload({})
        self.assertIn("balena_uuid", payload_unset)
        self.assertIsNone(payload_unset["balena_uuid"])

        payload_blank = self._capture_send_payload({"BALENA_DEVICE_UUID": "   "})
        self.assertIn("balena_uuid", payload_blank)
        self.assertIsNone(payload_blank["balena_uuid"])


if __name__ == "__main__":
    unittest.main()
