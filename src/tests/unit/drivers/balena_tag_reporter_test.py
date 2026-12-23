"""Unit tests for the stateless openBalena Pine v7 device-tag module.

All HTTP traffic is intercepted by ``httpx.MockTransport``, so no test
contacts a live openBalena server and every identifier is synthetic.
"""

from __future__ import annotations

import json
import threading
import time

import httpx
import pytest

import drivers.BalenaTagReporter as module
from drivers.BalenaTagReporter import (
    ACCURACY_TAG_KEY,
    API_KEY_VARIABLE,
    API_URL_VARIABLE,
    DEVICE_UUID_VARIABLE,
    HTTP_TIMEOUT_SECONDS,
    REALSENSE_EXTRINSICS_BACKUP_TAG_KEY,
    REALSENSE_HEALTH_TAG_KEY,
    SERIAL_TAG_KEY,
    STATE_CALIBRATED,
    STATE_CALIBRATING,
    STATE_HEALTHY,
    STATE_UNHEALTHY,
    TAG_KEY,
    _TagWorker,
    _pine_base_url,
    clear_tag,
    read_tag,
    set_tag,
    write_tag,
)

DEVICE_UUID = "fixture-device-uuid"
DEVICE_ID = 42
API_URL = "https://api.example.invalid"
BASE_URL = "https://api.example.invalid/v7"
VALID_ENV = {
    API_URL_VARIABLE: API_URL,
    API_KEY_VARIABLE: "fixture-api-key",
    DEVICE_UUID_VARIABLE: DEVICE_UUID,
}


@pytest.fixture(autouse=True)
def reset_reporter_state():
    module._reset_for_tests()
    yield
    module._reset_for_tests()


def wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return False


class FakePineServer:
    """In-memory openBalena Pine v7 responder for ``httpx.MockTransport``."""

    def __init__(
        self,
        *,
        initial_tags: dict[str, str] | None = None,
        failures: list[Exception | httpx.Response] | None = None,
        hold: threading.Event | None = None,
        entered: threading.Event | None = None,
        fail_on_write=None,
        conflict_status: int = 409,
    ) -> None:
        self.tags = dict(initial_tags or {})
        self.failures = list(failures or [])
        self.hold = hold
        self.entered = entered
        self.fail_on_write = fail_on_write
        self.conflict_status = conflict_status
        self.device_lookups = 0
        self.writes: list[tuple[str, str, str | None]] = []
        self.clients: list[httpx.Client] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/device"):
            self.device_lookups += 1
            return httpx.Response(200, json={"d": [{"id": DEVICE_ID}]})

        if request.url.path.endswith("/device_tag"):
            if request.method == "GET":
                if self.failures:
                    failure = self.failures.pop(0)
                    if isinstance(failure, Exception):
                        raise failure
                    return failure
                filt = request.url.params.get("$filter", "")
                for key, value in self.tags.items():
                    if f"tag_key eq '{key}'" in filt:
                        return httpx.Response(200, json={"d": [{"value": value}]})
                return httpx.Response(200, json={"d": []})

            if self.entered is not None:
                self.entered.set()
            if self.hold is not None:
                self.hold.wait(5.0)

            if request.method == "POST":
                body = json.loads(request.content)
                key, value = body["tag_key"], body["value"]
                self.writes.append(("POST", key, value))
                if self.fail_on_write is not None:
                    err = self.fail_on_write(key, value)
                    if err is not None:
                        raise err
                if self.failures:
                    failure = self.failures.pop(0)
                    if isinstance(failure, Exception):
                        raise failure
                    return failure
                if key in self.tags:
                    return httpx.Response(
                        self.conflict_status,
                        text="Unique key constraint violated",
                    )
                self.tags[key] = value
                return httpx.Response(201, json={"id": 1, **body})

            if request.method == "PATCH":
                filt = request.url.params.get("$filter", "")
                key = filt.split("tag_key eq '", 1)[1].split("'", 1)[0]
                value = json.loads(request.content)["value"]
                self.writes.append(("PATCH", key, value))
                self.tags[key] = value
                return httpx.Response(200, text="OK")

            if request.method == "DELETE":
                filt = request.url.params.get("$filter", "")
                key = filt.split("tag_key eq '", 1)[1].split("'", 1)[0]
                self.writes.append(("DELETE", key, None))
                if self.failures:
                    failure = self.failures.pop(0)
                    if isinstance(failure, Exception):
                        raise failure
                    return failure
                self.tags.pop(key, None)
                return httpx.Response(200, text="OK")

        return httpx.Response(404)

    def client_factory(self) -> httpx.Client:
        client = httpx.Client(transport=httpx.MockTransport(self.handler))
        self.clients.append(client)
        return client


def test_tag_key_contracts():
    assert TAG_KEY == "BME688_CALIBRATED_STATE"
    assert ACCURACY_TAG_KEY == "BME688_IAQ_ACCURACY"
    assert SERIAL_TAG_KEY == "RPI_SERIAL"
    assert REALSENSE_HEALTH_TAG_KEY == "REALSENSE_HEALTH"
    assert REALSENSE_EXTRINSICS_BACKUP_TAG_KEY == "REALSENSE_EXTRINSICS_BACKUP"


def test_pine_base_url_normalization():
    for api_url in (
        "https://api.example.invalid",
        "https://api.example.invalid/",
        "https://api.example.invalid/v7",
        "api.example.invalid",
        "example.invalid",
    ):
        assert _pine_base_url(api_url) == "https://api.example.invalid/v7"

    assert _pine_base_url("https://api.example.invalid:8443") == (
        "https://api.example.invalid:8443/v7"
    )
    assert _pine_base_url("https://other.example.invalid") == (
        "https://api.other.example.invalid/v7"
    )
    for invalid in ("", "   ", "https://", "https://api."):
        assert _pine_base_url(invalid) is None


def test_default_client_factory_enforces_tls_timeout_and_bearer_auth():
    client = module._default_client_factory("fixture-api-key")
    try:
        assert client.timeout.connect == HTTP_TIMEOUT_SECONDS
        assert client.headers["Authorization"] == "Bearer fixture-api-key"
    finally:
        client.close()


@pytest.mark.parametrize("conflict_status", [409, 400])
def test_read_and_write_tag_upsert_delete_cache_device_id_and_redact_errors(
    conflict_status, monkeypatch, caplog
):
    server = FakePineServer(
        initial_tags={REALSENSE_EXTRINSICS_BACKUP_TAG_KEY: '  {"d":0.305}  '},
        conflict_status=conflict_status,
    )
    for name in (API_URL_VARIABLE, API_KEY_VARIABLE, DEVICE_UUID_VARIABLE):
        monkeypatch.delenv(name, raising=False)
    assert read_tag(TAG_KEY) is None

    for name, value in VALID_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(module, "_default_client_factory", lambda _key: server.client_factory())

    assert read_tag(REALSENSE_EXTRINSICS_BACKUP_TAG_KEY) == '{"d":0.305}'
    assert read_tag("MISSING") is None

    assert write_tag(TAG_KEY, STATE_CALIBRATING) is True
    assert write_tag(TAG_KEY, STATE_CALIBRATED) is True
    assert write_tag(TAG_KEY, None) is True
    assert server.tags.get(TAG_KEY) is None
    assert server.device_lookups == 1
    assert server.writes == [
        ("POST", TAG_KEY, STATE_CALIBRATING),
        ("POST", TAG_KEY, STATE_CALIBRATED),
        ("PATCH", TAG_KEY, STATE_CALIBRATED),
        ("DELETE", TAG_KEY, None),
    ]
    assert all(client.is_closed for client in server.clients)

    failing = FakePineServer(
        failures=[
            httpx.HTTPStatusError(
                "Bearer fixture-secret-token",
                request=httpx.Request("GET", f"{BASE_URL}/device_tag"),
                response=httpx.Response(401, text="Bearer fixture-secret-token"),
            ),
            RuntimeError("Bearer fixture-secret-token"),
        ]
    )
    monkeypatch.setattr(module, "_default_client_factory", lambda _key: failing.client_factory())
    with caplog.at_level("WARNING"):
        assert read_tag(TAG_KEY) is None
        assert write_tag(TAG_KEY, STATE_UNHEALTHY) is False

    text = "\n".join(record.message for record in caplog.records)
    assert "fixture-secret-token" not in text
    assert "HTTPStatusError HTTP 401" in text
    assert "RuntimeError" in text
    assert all(client.is_closed for client in failing.clients)


def test_missing_or_invalid_env_warns_once_and_spawns_no_worker(monkeypatch, caplog):
    monkeypatch.delenv(API_URL_VARIABLE, raising=False)
    monkeypatch.delenv(API_KEY_VARIABLE, raising=False)
    monkeypatch.delenv(DEVICE_UUID_VARIABLE, raising=False)

    with caplog.at_level("WARNING"):
        set_tag(TAG_KEY, STATE_CALIBRATED)
        set_tag(TAG_KEY, STATE_UNHEALTHY)
        clear_tag(ACCURACY_TAG_KEY)

    assert len(caplog.records) == 1
    assert "is disabled" in caplog.records[0].message
    assert module._worker is None

    module._reset_for_tests()
    monkeypatch.setenv(API_URL_VARIABLE, "https://")
    monkeypatch.setenv(API_KEY_VARIABLE, "fixture-api-key")
    monkeypatch.setenv(DEVICE_UUID_VARIABLE, DEVICE_UUID)

    caplog.clear()
    with caplog.at_level("WARNING"):
        set_tag(TAG_KEY, STATE_CALIBRATED)
        set_tag(TAG_KEY, STATE_UNHEALTHY)

    assert len(caplog.records) == 1
    assert "not a usable API address" in caplog.records[0].message
    assert module._worker is None


def test_module_set_and_clear_tag_publish_deduplicate_and_exit_idle(monkeypatch):
    server = FakePineServer()
    for name, value in VALID_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(module, "_default_client_factory", lambda _key: server.client_factory())

    set_tag(TAG_KEY, STATE_CALIBRATED)
    assert wait_for(lambda: server.tags.get(TAG_KEY) == STATE_CALIBRATED)
    assert wait_for(lambda: module._worker is not None and not module._worker.is_active)
    assert server.clients[0].is_closed is True

    # Duplicate value is suppressed without spawning a new client.
    set_tag(TAG_KEY, STATE_CALIBRATED)
    assert len(server.clients) == 1

    set_tag(REALSENSE_HEALTH_TAG_KEY, STATE_HEALTHY)
    clear_tag(TAG_KEY)
    assert wait_for(
        lambda: server.tags.get(REALSENSE_HEALTH_TAG_KEY) == STATE_HEALTHY
        and TAG_KEY not in server.tags
    )
    assert wait_for(lambda: not module._worker.is_active)
    assert all(client.is_closed for client in server.clients)


def test_in_flight_superseding_and_aba_revert(monkeypatch):
    hold = threading.Event()
    entered = threading.Event()
    server = FakePineServer(hold=hold, entered=entered)
    for name, value in VALID_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(module, "_default_client_factory", lambda _key: server.client_factory())
    worker = _TagWorker(retry_delays=(0.01,))

    hold.set()
    assert worker.submit(TAG_KEY, STATE_CALIBRATED) is True
    assert wait_for(lambda: not worker.is_active)

    hold.clear()
    entered.clear()
    assert worker.submit(TAG_KEY, STATE_CALIBRATING) is True
    assert entered.wait(5.0)
    # Duplicate of in-flight value is suppressed; supersede + revert to CALIBRATED is not.
    assert worker.submit(TAG_KEY, STATE_CALIBRATING) is False
    assert worker.submit(TAG_KEY, STATE_UNHEALTHY) is True
    assert worker.submit(TAG_KEY, STATE_CALIBRATED) is True

    hold.set()
    assert wait_for(lambda: not worker.is_active)
    assert server.tags[TAG_KEY] == STATE_CALIBRATED
    assert [v for m, _, v in server.writes if m == "POST"] == [
        STATE_CALIBRATED,
        STATE_CALIBRATING,
        STATE_CALIBRATED,
    ]


def test_bounded_retry_exhaustion_gives_up_and_exits(monkeypatch, caplog):
    server = FakePineServer(
        failures=[RuntimeError("offline"), RuntimeError("offline"), RuntimeError("offline")]
    )
    for name, value in VALID_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(module, "_default_client_factory", lambda _key: server.client_factory())
    worker = _TagWorker(retry_delays=(0.01, 0.01))

    with caplog.at_level("WARNING"):
        assert worker.submit(TAG_KEY, STATE_CALIBRATED) is True
        assert wait_for(lambda: not worker.is_active)

    assert len(server.writes) == 3
    assert any("Giving up on Balena device tag" in r.message for r in caplog.records)
    assert all(client.is_closed for client in server.clients)


def test_superseding_during_backoff_wakes_immediately_with_fresh_budget(monkeypatch):
    failed = threading.Event()

    def fail_calibrating(key, value):
        if key == TAG_KEY and value == STATE_CALIBRATING:
            failed.set()
            return RuntimeError("token=fixture-secret offline")
        return None

    server = FakePineServer(fail_on_write=fail_calibrating)
    for name, value in VALID_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(module, "_default_client_factory", lambda _key: server.client_factory())
    worker = _TagWorker(retry_delays=(30.0,))

    assert worker.submit(TAG_KEY, STATE_CALIBRATING) is True
    assert failed.wait(5.0)
    assert wait_for(lambda: all(c.is_closed for c in server.clients))

    started = time.monotonic()
    assert worker.submit(TAG_KEY, STATE_UNHEALTHY) is True
    assert wait_for(lambda: server.tags.get(TAG_KEY) == STATE_UNHEALTHY)
    assert wait_for(lambda: not worker.is_active)
    assert time.monotonic() - started < 2.0


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
