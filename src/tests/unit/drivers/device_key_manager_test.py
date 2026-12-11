"""
Unit tests for DeviceKeyManager self-enrollment, persistence, locking, and BLE integration.
"""

import json
import logging
import os
import stat
from pathlib import Path

import httpx
import pytest

from drivers.DeviceKeyManager import (
    BME688_STATE_FILENAME,
    CREDENTIALS_FILENAME,
    PROTECTED_DATA_FILES,
    DeviceKeyManager,
    _default_enroll_client_factory,
)
from drivers.NetworkDriver import BluetoothDriver
from helpers import RequestHandler


def _make_client_factory(handler):
    return lambda: httpx.Client(transport=httpx.MockTransport(handler))


def test_default_enroll_client_factory_enforces_tls_verification(monkeypatch):
    captured = {}

    class FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(httpx, "Client", FakeClient)
    _default_enroll_client_factory(timeout=12.0)

    assert captured["verify"] is True
    assert captured["timeout"] == 12.0


def test_env_fastapi_key_takes_precedence_without_network(tmp_path):
    called = []

    def fail_if_called(request):
        called.append(request)
        return httpx.Response(500)

    manager = DeviceKeyManager(
        data_dir=str(tmp_path),
        environ={
            "FASTAPI_KEY": "fixture-env-key",
            "BALENA_DEVICE_UUID": "0123456789abcdef0123456789abcdef",
            "BALENA_API_KEY": "fixture-balena-token",
        },
        client_factory=_make_client_factory(fail_if_called),
    )

    key = manager.ensure_api_key(
        device_id="fixture-bin-0001",
        endpoint_url="https://api.example.invalid:443",
    )

    assert key == "fixture-env-key"
    assert called == []


def test_first_time_enrollment_persists_0600_key_and_reuses_it(tmp_path):
    fixture = json.loads(
        (
            Path(__file__).resolve().parents[2]
            / "fixtures/contracts/enroll_payload.json"
        ).read_text(encoding="utf-8")
    )
    requests_seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(
            {
                "method": request.method,
                "url": str(request.url),
                "auth": request.headers.get("Authorization"),
                "json": json.loads(request.content.decode("utf-8")),
            }
        )
        return httpx.Response(201, json=fixture["response"])

    env = {
        "BALENA_DEVICE_UUID": fixture["request"]["balena_uuid"],
        "BALENA_API_KEY": "fixture-balena-secret-token",
    }
    manager = DeviceKeyManager(
        data_dir=str(tmp_path),
        environ=env,
        client_factory=_make_client_factory(handler),
    )

    key = manager.ensure_api_key(
        device_id=fixture["request"]["deviceID"],
        endpoint_url="https://api.example.invalid:443",
    )

    assert key == fixture["response"]["apiKey"]
    assert len(requests_seen) == 1
    assert requests_seen[0]["method"] == "POST"
    assert requests_seen[0]["url"] == "https://api.example.invalid/api/auth/enroll"
    assert requests_seen[0]["auth"] == "Bearer fixture-balena-secret-token"
    assert requests_seen[0]["json"] == fixture["request"]

    creds_path = tmp_path / CREDENTIALS_FILENAME
    assert creds_path.is_file()
    assert stat.S_IMODE(os.stat(creds_path).st_mode) == 0o600
    persisted = json.loads(creds_path.read_text(encoding="utf-8"))
    assert persisted["apiKey"] == fixture["response"]["apiKey"]

    # A second process / manager instance reads the persisted key without calling network
    second_manager = DeviceKeyManager(
        data_dir=str(tmp_path),
        environ=env,
        client_factory=_make_client_factory(
            lambda req: (_ for _ in ()).throw(AssertionError("unexpected enroll call"))
        ),
    )
    assert (
        second_manager.ensure_api_key(
            device_id=fixture["request"]["deviceID"],
            endpoint_url="https://api.example.invalid:443",
        )
        == fixture["response"]["apiKey"]
    )


def test_enrollment_failures_throttle_and_never_log_secrets(tmp_path, caplog):
    now = [100.0]
    calls = []
    secret_balena_token = "fixture-super-secret-balena-token"

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(503, json={"detail": "upstream unavailable"})

    manager = DeviceKeyManager(
        data_dir=str(tmp_path),
        environ={
            "BALENA_DEVICE_UUID": "0123456789abcdef0123456789abcdef",
            "BALENA_API_KEY": secret_balena_token,
        },
        client_factory=_make_client_factory(handler),
        clock=lambda: now[0],
        retry_interval_seconds=30.0,
    )

    with caplog.at_level(logging.WARNING):
        first = manager.ensure_api_key(
            device_id="fixture-bin-0001",
            endpoint_url="https://api.example.invalid:443",
        )
        # Immediate second call should be throttled
        now[0] = 110.0
        second = manager.ensure_api_key(
            device_id="fixture-bin-0001",
            endpoint_url="https://api.example.invalid:443",
        )
        # force_retry=True bypasses throttle (used by BLE ABC2 after Wi-Fi connects)
        third = manager.ensure_api_key(
            device_id="fixture-bin-0001",
            endpoint_url="https://api.example.invalid:443",
            force_retry=True,
        )

    assert first is None
    assert second is None
    assert third is None
    assert len(calls) == 2
    assert secret_balena_token not in caplog.text


def test_enrollment_409_and_transport_error_degrade_safely(tmp_path):
    env = {
        "BALENA_DEVICE_UUID": "0123456789abcdef0123456789abcdef",
        "BALENA_API_KEY": "fixture-balena-token",
    }

    conflict_mgr = DeviceKeyManager(
        data_dir=str(tmp_path),
        environ=env,
        client_factory=_make_client_factory(lambda req: httpx.Response(409)),
    )
    assert (
        conflict_mgr.ensure_api_key(
            device_id="fixture-bin-0001",
            endpoint_url="https://api.example.invalid:443",
        )
        is None
    )

    def raise_connect_error(request):
        raise httpx.ConnectError("offline", request=request)

    offline_mgr = DeviceKeyManager(
        data_dir=str(tmp_path),
        environ=env,
        client_factory=_make_client_factory(raise_connect_error),
    )
    assert (
        offline_mgr.ensure_api_key(
            device_id="fixture-bin-0001",
            endpoint_url="https://api.example.invalid:443",
        )
        is None
    )


def test_missing_config_warns_once_and_corrupt_cache_does_not_crash(tmp_path, caplog):
    (tmp_path / CREDENTIALS_FILENAME).write_text("{not-json", encoding="utf-8")

    manager = DeviceKeyManager(data_dir=str(tmp_path), environ={})
    with caplog.at_level(logging.WARNING):
        assert (
            manager.ensure_api_key(
                device_id="fixture-bin-0001",
                endpoint_url=None,
            )
            is None
        )
        assert (
            manager.ensure_api_key(
                device_id="fixture-bin-0001",
                endpoint_url=None,
            )
            is None
        )

    disabled_warnings = [
        rec.message
        for rec in caplog.records
        if "FastAPI self-enrollment disabled" in rec.message
    ]
    assert len(disabled_warnings) == 1


def test_request_handler_and_ble_abc2_enroll_lazily(tmp_path, monkeypatch):
    monkeypatch.delenv("FASTAPI_KEY", raising=False)
    monkeypatch.setenv("ENDPOINT", "api.example.invalid")
    monkeypatch.setenv("PORT", "443")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            201,
            json={
                "apiKey": "fixture-ble-enrolled-key",
                "deviceID": "fixture-pi-serial",
                "balena_uuid": "0123456789abcdef0123456789abcdef",
                "key_prefix": "fixture-bl",
                "created_at": "2026-01-01T00:00:00Z",
            },
        )

    manager = DeviceKeyManager(
        data_dir=str(tmp_path),
        environ={
            "BALENA_DEVICE_UUID": "0123456789abcdef0123456789abcdef",
            "BALENA_API_KEY": "fixture-balena-token",
        },
        client_factory=_make_client_factory(handler),
    )

    rh = RequestHandler(dataDir=str(tmp_path), key_manager=manager)
    rh.serial = "fixture-pi-serial"

    # Simulate BLE ABC2 characteristic read after Wi-Fi setup succeeds
    api_service = BluetoothDriver.APISetupService.__new__(
        BluetoothDriver.APISetupService
    )
    api_service.requests = rh
    raw_bytes = BluetoothDriver.APISetupService.getAPIKey.getter_func(api_service, {})
    payload = json.loads(raw_bytes.decode("utf-8"))

    assert payload == {
        "apiKey": "fixture-ble-enrolled-key",
        "deviceID": "fixture-pi-serial",
    }


def test_debug_clear_cache_preserves_enrolled_credentials(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    src_dir = tmp_path / "src"
    data_dir.mkdir()
    src_dir.mkdir()

    creds = data_dir / CREDENTIALS_FILENAME
    creds.write_text('{"apiKey": "fixture-keep-me"}', encoding="utf-8")
    bme_state = data_dir / BME688_STATE_FILENAME
    bme_state.write_text("[0, 1, 2]", encoding="utf-8")
    cal_dir = data_dir / "calibration"
    cal_dir.mkdir()
    extrinsics = cal_dir / "realsense_extrinsics.json"
    extrinsics.write_text('{"floor_distance_m": 0.305}', encoding="utf-8")
    stale_scan = data_dir / "colorImage_2026-01-01--00-00-00.jpg"
    stale_scan.write_bytes(b"fake-image")

    monkeypatch.chdir(src_dir)
    debug_service = BluetoothDriver.DebugService.__new__(BluetoothDriver.DebugService)
    assert debug_service._clearCache() is True

    assert creds.is_file()
    assert bme_state.is_file()
    assert extrinsics.is_file()
    assert not stale_scan.exists()
    assert CREDENTIALS_FILENAME in PROTECTED_DATA_FILES
    assert BME688_STATE_FILENAME in PROTECTED_DATA_FILES
    assert "calibration" in PROTECTED_DATA_FILES
    assert "calibration/realsense_extrinsics.json" in PROTECTED_DATA_FILES
