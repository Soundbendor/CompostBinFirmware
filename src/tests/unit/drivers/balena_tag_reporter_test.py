"""
Unit tests for the openBalena device-tag reporter.

The balena SDK is replaced by a recording fake, so no test contacts openBalena
and every identifier is synthetic.
"""

import threading
import time

import pytest

import drivers.BalenaTagReporter as balena_tag_reporter_module
from drivers.BalenaTagReporter import (
    ACCURACY_MIN_INTERVAL_SECONDS,
    ACCURACY_TAG_KEY,
    API_KEY_VARIABLE,
    API_URL_VARIABLE,
    DEVICE_UUID_VARIABLE,
    RETRY_MAX_DELAY_SECONDS,
    RETRY_INITIAL_DELAY_SECONDS,
    SDK_TIMEOUT_SECONDS,
    SERIAL_TAG_KEY,
    STATE_CALIBRATED,
    STATE_CALIBRATING,
    STATE_UNHEALTHY,
    TAG_KEY,
    BalenaTagReporter,
    _TimedRequestsProxy,
    _balena_host_from_api_url,
    _default_client_factory,
    next_retry_delay,
)

DEVICE_UUID = "fixture-device-uuid"
API_URL = "https://api.example.invalid"


class FrozenClock:
    """Monotonic clock that never advances, holding retry waits open until stopped."""

    def __init__(self, now=1_000.0):
        self.now = now

    def __call__(self):
        return self.now


class AdvancingClock:
    """
    Monotonic clock that jumps past any pending retry deadline on every reading,
    so retry loops resolve without real waiting.
    """

    def __init__(self, step=10_000.0, now=1_000.0):
        self.now = now
        self._step = step

    def __call__(self):
        now = self.now
        self.now += self._step
        return now


class FakeTagResource:
    def __init__(self, calls, failures, hold, entered, removals=None):
        self._calls = calls
        self._failures = failures
        self._hold = hold
        self._entered = entered
        self._removals = [] if removals is None else removals

    def set(self, device_uuid, tag_key, value):
        """Records every attempt, including the ones that fail."""
        self._entered.set()
        if self._hold is not None:
            self._hold.wait(5.0)
        self._calls.append((device_uuid, tag_key, value))
        if self._failures:
            raise self._failures.pop(0)

    def remove(self, device_uuid, tag_key):
        """Records every removal attempt, including the ones that fail."""
        self._entered.set()
        if self._hold is not None:
            self._hold.wait(5.0)
        self._removals.append((device_uuid, tag_key))
        if self._failures:
            raise self._failures.pop(0)


class FakeDevice:
    def __init__(self, tags):
        self.tags = tags


class FakeModels:
    def __init__(self, device):
        self.device = device


class FakeClient:
    """
    Imitates balena.Balena. ``failures`` and ``hold`` are shared with the fake
    tag resource so tests can force retries and in-flight requests.
    """

    def __init__(self, calls, failures=None, hold=None, entered=None, removals=None):
        failures = [] if failures is None else failures
        entered = threading.Event() if entered is None else entered
        self.entered = entered
        self.models = FakeModels(
            FakeDevice(FakeTagResource(calls, failures, hold, entered, removals))
        )


def make_reporter(client_factory, clock=None):
    return BalenaTagReporter(
        tag_key=TAG_KEY,
        device_uuid=DEVICE_UUID,
        client_factory=client_factory,
        clock=clock or AdvancingClock(),
    )


def wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return False


@pytest.fixture(name="calls")
def calls_fixture():
    return []


def test_tag_key_matches_the_documented_contract():
    assert TAG_KEY == "BME688_CALIBRATED_STATE"


def test_serial_tag_key_matches_the_documented_contract():
    assert SERIAL_TAG_KEY == "RPI_SERIAL"


def test_api_url_is_reduced_to_a_balena_host():
    # The SDK builds its endpoint as https://api.<balena_host>/, so both the
    # full API address and the bare host must configure the same host.
    for api_url in (
        "https://api.example.invalid",
        "https://api.example.invalid/",
        "https://api.example.invalid/v7",
        "api.example.invalid",
        "example.invalid",
    ):
        assert _balena_host_from_api_url(api_url) == "example.invalid"

    assert _balena_host_from_api_url("https://api.example.invalid:8443") == (
        "example.invalid:8443"
    )
    assert _balena_host_from_api_url("https://other.example.invalid") == (
        "other.example.invalid"
    )


@pytest.mark.parametrize("api_url", ["", "   ", "https://", "https://api."])
def test_unusable_api_urls_yield_no_host(api_url):
    assert _balena_host_from_api_url(api_url) is None


def test_set_state_publishes_the_exact_tag_contract(calls):
    reporter = make_reporter(lambda: FakeClient(calls))
    try:
        assert reporter.set_state(STATE_CALIBRATED) is True
        assert wait_for(lambda: len(calls) == 1)
    finally:
        reporter.close()

    assert calls == [(DEVICE_UUID, TAG_KEY, STATE_CALIBRATED)]


def test_acknowledged_duplicates_are_suppressed(calls):
    reporter = make_reporter(lambda: FakeClient(calls))
    try:
        reporter.set_state(STATE_CALIBRATED)
        assert wait_for(lambda: len(calls) == 1)
        assert wait_for(lambda: reporter.acknowledged_state == STATE_CALIBRATED)

        assert reporter.set_state(STATE_CALIBRATED) is False
        time.sleep(0.1)
        assert len(calls) == 1
    finally:
        reporter.close()


def test_state_is_republished_on_every_process_start(calls):
    for _ in range(2):
        published = len(calls)
        reporter = make_reporter(lambda: FakeClient(calls))
        try:
            reporter.set_state(STATE_CALIBRATED)
            assert wait_for(lambda: len(calls) == published + 1)
        finally:
            reporter.close()

    assert [value for _, _, value in calls] == [
        STATE_CALIBRATED,
        STATE_CALIBRATED,
    ]


def test_a_newer_state_replaces_a_pending_older_state(calls):
    hold = threading.Event()
    entered = threading.Event()
    reporter = make_reporter(lambda: FakeClient(calls, hold=hold, entered=entered))
    try:
        reporter.set_state(STATE_CALIBRATING)
        assert entered.wait(5.0)

        # CALIBRATED only becomes pending; UNHEALTHY supersedes it before the
        # worker picks it up.
        reporter.set_state(STATE_CALIBRATED)
        assert reporter.set_state(STATE_UNHEALTHY) is True

        hold.set()
        assert wait_for(lambda: len(calls) == 2)
    finally:
        hold.set()
        reporter.close()

    assert [value for _, _, value in calls] == [STATE_CALIBRATING, STATE_UNHEALTHY]


def test_an_older_in_flight_response_does_not_discard_a_newer_update(calls):
    hold = threading.Event()
    entered = threading.Event()
    reporter = make_reporter(lambda: FakeClient(calls, hold=hold, entered=entered))
    try:
        reporter.set_state(STATE_CALIBRATING)
        assert entered.wait(5.0)
        reporter.set_state(STATE_UNHEALTHY)

        hold.set()
        assert wait_for(lambda: len(calls) == 2)
        assert wait_for(lambda: reporter.acknowledged_state == STATE_UNHEALTHY)

        # CALIBRATING was never acknowledged in this process, so it is not
        # suppressed even though openBalena saw it first.
        assert reporter.set_state(STATE_CALIBRATING) is True
    finally:
        hold.set()
        reporter.close()

    assert [value for _, _, value in calls][:2] == [STATE_CALIBRATING, STATE_UNHEALTHY]


def test_reverting_to_acknowledged_state_while_new_state_is_in_flight(calls):
    hold = threading.Event()
    hold.set()
    entered = threading.Event()
    reporter = make_reporter(lambda: FakeClient(calls, hold=hold, entered=entered))
    try:
        assert reporter.set_state(STATE_CALIBRATED) is True
        assert wait_for(lambda: reporter.acknowledged_state == STATE_CALIBRATED)

        # Hold the next publish so CALIBRATING stays in flight while CALIBRATED arrives.
        hold.clear()
        entered.clear()
        assert reporter.set_state(STATE_CALIBRATING) is True
        assert entered.wait(5.0)

        assert reporter.set_state(STATE_CALIBRATED) is True

        hold.set()
        assert wait_for(lambda: len(calls) == 3)
        assert wait_for(lambda: reporter.acknowledged_state == STATE_CALIBRATED)
    finally:
        hold.set()
        reporter.close()

    assert [value for _, _, value in calls] == [
        STATE_CALIBRATED,
        STATE_CALIBRATING,
        STATE_CALIBRATED,
    ]


def test_reverting_to_acknowledged_state_during_retry_backoff(calls, caplog):
    failed_calibrating = threading.Event()

    class RetryingTagResource:
        def set(self, device_uuid, tag_key, value):
            calls.append((device_uuid, tag_key, value))
            if value == STATE_CALIBRATING and not failed_calibrating.is_set():
                failed_calibrating.set()
                raise RuntimeError("offline")

    client = FakeModels(FakeDevice(RetryingTagResource()))
    wrapper = type("Client", (), {"models": client})()
    # Real monotonic clock ensures CALIBRATING enters a 5s retry wait rather than spinning.
    reporter = BalenaTagReporter(
        tag_key=TAG_KEY,
        device_uuid=DEVICE_UUID,
        client_factory=lambda: wrapper,
    )
    try:
        assert reporter.set_state(STATE_UNHEALTHY) is True
        assert wait_for(lambda: reporter.acknowledged_state == STATE_UNHEALTHY)

        with caplog.at_level("WARNING"):
            assert reporter.set_state(STATE_CALIBRATING) is True
            assert failed_calibrating.wait(5.0)
            assert wait_for(
                lambda: any(
                    "Reporting Balena device tag" in record.message
                    for record in caplog.records
                )
            )

        # Reverting to UNHEALTHY must not be suppressed by acknowledged_state == UNHEALTHY.
        assert reporter.set_state(STATE_UNHEALTHY) is True
        assert wait_for(lambda: len(calls) == 3)
        assert wait_for(lambda: reporter.acknowledged_state == STATE_UNHEALTHY)
    finally:
        reporter.close()

    assert [value for _, _, value in calls] == [
        STATE_UNHEALTHY,
        STATE_CALIBRATING,
        STATE_UNHEALTHY,
    ]


def test_in_flight_duplicate_is_suppressed(calls):
    hold = threading.Event()
    entered = threading.Event()
    reporter = make_reporter(lambda: FakeClient(calls, hold=hold, entered=entered))
    try:
        assert reporter.set_state(STATE_CALIBRATING) is True
        assert entered.wait(5.0)

        assert reporter.set_state(STATE_CALIBRATING) is False

        hold.set()
        assert wait_for(lambda: reporter.acknowledged_state == STATE_CALIBRATING)
        time.sleep(0.05)
    finally:
        hold.set()
        reporter.close()

    assert [value for _, _, value in calls] == [STATE_CALIBRATING]


def test_failures_are_retried_until_acknowledged(calls):
    failures = [RuntimeError("first"), RuntimeError("second")]
    reporter = make_reporter(lambda: FakeClient(calls, failures=failures))
    try:
        reporter.set_state(STATE_CALIBRATED)
        assert wait_for(lambda: len(calls) == 3)
        assert wait_for(lambda: reporter.acknowledged_state == STATE_CALIBRATED)
    finally:
        reporter.close()

    assert [value for _, _, value in calls] == [STATE_CALIBRATED] * 3


def test_retry_backoff_doubles_to_the_documented_maximum():
    delay = RETRY_INITIAL_DELAY_SECONDS
    observed = []
    for _ in range(10):
        observed.append(delay)
        delay = next_retry_delay(delay)

    assert observed[:3] == [5.0, 10.0, 20.0]
    assert observed[-1] == RETRY_MAX_DELAY_SECONDS


def test_backoff_is_abandoned_when_a_newer_state_arrives(calls, caplog):
    failed = threading.Event()

    class FailCalibrating:
        def set(self, device_uuid, tag_key, value):
            calls.append((device_uuid, tag_key, value))
            if value == STATE_CALIBRATING:
                failed.set()
                raise RuntimeError("offline")

    client = type("Client", (), {"models": FakeModels(FakeDevice(FailCalibrating()))})()
    # Real monotonic clock puts CALIBRATING into a 5s retry sleep; queueing
    # UNHEALTHY must interrupt that sleep immediately.
    reporter = BalenaTagReporter(
        tag_key=TAG_KEY,
        device_uuid=DEVICE_UUID,
        client_factory=lambda: client,
    )
    try:
        with caplog.at_level("WARNING"):
            reporter.set_state(STATE_CALIBRATING)
            assert failed.wait(5.0)
            assert wait_for(
                lambda: any(
                    "Reporting Balena device tag" in record.message
                    for record in caplog.records
                )
            )

        started = time.monotonic()
        assert reporter.set_state(STATE_UNHEALTHY) is True
        assert wait_for(lambda: reporter.acknowledged_state == STATE_UNHEALTHY)
        assert time.monotonic() - started < 2.0
    finally:
        reporter.close()

    assert [value for _, _, value in calls] == [STATE_CALIBRATING, STATE_UNHEALTHY]


def test_failure_logs_omit_credentials_and_request_details(calls, caplog):
    failures = [RuntimeError("token=fixture-secret url=https://api.example.invalid")]
    reporter = make_reporter(lambda: FakeClient(calls, failures=failures), FrozenClock())
    try:
        with caplog.at_level("WARNING"):
            reporter.set_state(STATE_UNHEALTHY)
            assert wait_for(
                lambda: any(
                    "Reporting Balena device tag" in record.message
                    for record in caplog.records
                )
            )
    finally:
        reporter.close()

    text = "\n".join(record.message for record in caplog.records)
    assert "fixture-secret" not in text
    assert "RuntimeError" in text


def test_from_environment_builds_the_sdk_client(calls, monkeypatch):
    built = []

    def fake_default_client_factory(api_host, api_key):
        built.append((api_host, api_key))
        return FakeClient(calls)

    monkeypatch.setattr(
        balena_tag_reporter_module,
        "_default_client_factory",
        fake_default_client_factory,
    )

    reporter = BalenaTagReporter.from_environment(
        environ={
            API_URL_VARIABLE: API_URL,
            API_KEY_VARIABLE: "fixture-api-key",
            DEVICE_UUID_VARIABLE: DEVICE_UUID,
        },
    )
    try:
        assert reporter is not None
        assert reporter.tag_key == TAG_KEY
        reporter.set_state(STATE_CALIBRATED)
        assert wait_for(lambda: bool(built))
        assert wait_for(lambda: len(calls) == 1)
    finally:
        reporter.close()

    assert built == [("example.invalid", "fixture-api-key")]
    assert calls == [(DEVICE_UUID, TAG_KEY, STATE_CALIBRATED)]


def test_from_environment_is_disabled_and_warns_without_credentials(caplog):
    with caplog.at_level("WARNING"):
        reporter = BalenaTagReporter.from_environment(environ={})

    assert reporter is None
    warnings = [
        record
        for record in caplog.records
        if "is disabled" in record.message and TAG_KEY in record.message
    ]
    assert len(warnings) == 1
    for name in (API_URL_VARIABLE, API_KEY_VARIABLE, DEVICE_UUID_VARIABLE):
        assert name in warnings[0].message


def test_from_environment_is_disabled_for_an_unusable_api_url(caplog):
    with caplog.at_level("WARNING"):
        reporter = BalenaTagReporter.from_environment(
            environ={
                API_URL_VARIABLE: "https://",
                API_KEY_VARIABLE: "fixture-api-key",
                DEVICE_UUID_VARIABLE: DEVICE_UUID,
            }
        )

    assert reporter is None
    assert any("not a usable API address" in record.message for record in caplog.records)


def test_failure_logs_include_http_status_code_without_response_body(calls, caplog):
    class FakeRequestError(Exception):
        def __init__(self, body, status_code):
            super().__init__(body)
            self.body = body
            self.status_code = status_code

    failures = [FakeRequestError("Bearer fixture-secret", 401)]
    reporter = make_reporter(lambda: FakeClient(calls, failures=failures), FrozenClock())
    try:
        with caplog.at_level("WARNING"):
            reporter.set_state(STATE_UNHEALTHY)
            assert wait_for(
                lambda: any(
                    "Reporting Balena device tag" in record.message
                    for record in caplog.records
                )
            )
    finally:
        reporter.close()

    text = "\n".join(record.message for record in caplog.records)
    assert "FakeRequestError HTTP 401" in text
    assert "fixture-secret" not in text


def test_default_client_factory_enforces_http_timeout_on_sdk_requests(monkeypatch):
    import balena.balena_auth as balena_auth
    import balena.pine as balena_pine

    recorded = []

    class FakeRequests:
        def request(self, method, url, **kwargs):
            recorded.append(("request", method, url, kwargs))
            return "ok"

        def get(self, url, **kwargs):
            recorded.append(("get", "GET", url, kwargs))
            return "ok"

    fake_pine_requests = FakeRequests()
    fake_auth_requests = FakeRequests()
    monkeypatch.setattr(balena_pine, "requests", fake_pine_requests)
    monkeypatch.setattr(balena_auth, "requests", fake_auth_requests)

    _default_client_factory("example.invalid", "fixture-api-key")
    first_pine_proxy = balena_pine.requests
    first_auth_proxy = balena_auth.requests

    assert isinstance(first_pine_proxy, _TimedRequestsProxy)
    assert isinstance(first_auth_proxy, _TimedRequestsProxy)

    # Calling the factory again must be idempotent and not double-wrap.
    _default_client_factory("example.invalid", "fixture-api-key")
    assert balena_pine.requests is first_pine_proxy
    assert balena_auth.requests is first_auth_proxy

    balena_pine.requests.request("GET", "https://api.example.invalid/v7/device")
    balena_auth.requests.get("https://api.example.invalid/whoami")
    balena_pine.requests.request(
        "PATCH", "https://api.example.invalid/v7/device_tag", timeout=12.0
    )

    assert recorded[0][3]["timeout"] == SDK_TIMEOUT_SECONDS
    assert recorded[1][3]["timeout"] == SDK_TIMEOUT_SECONDS
    assert recorded[2][3]["timeout"] == 12.0


def test_set_state_after_close_is_ignored(calls):
    reporter = make_reporter(lambda: FakeClient(calls))
    reporter.close()

    assert reporter.set_state(STATE_CALIBRATED) is False
    time.sleep(0.1)
    assert calls == []


def test_accuracy_tag_key_and_interval_match_contract():
    assert ACCURACY_TAG_KEY == "BME688_IAQ_ACCURACY"
    assert ACCURACY_MIN_INTERVAL_SECONDS == 60.0


def test_min_interval_publishes_first_update_immediately_and_coalesces_bursts(calls):
    reporter = BalenaTagReporter(
        tag_key=ACCURACY_TAG_KEY,
        device_uuid=DEVICE_UUID,
        client_factory=lambda: FakeClient(calls),
        min_interval_seconds=0.15,
    )
    try:
        assert reporter.set_state("0") is True
        assert wait_for(lambda: len(calls) == 1)

        # Rapid transitions inside the coalesce window collapse to the latest value.
        assert reporter.set_state("1") is True
        assert reporter.set_state("2") is True
        assert reporter.set_state("3") is True
        assert wait_for(lambda: len(calls) == 2)
        assert wait_for(lambda: reporter.acknowledged_state == "3")
    finally:
        reporter.close()

    assert calls == [
        (DEVICE_UUID, ACCURACY_TAG_KEY, "0"),
        (DEVICE_UUID, ACCURACY_TAG_KEY, "3"),
    ]


def test_clear_state_bypasses_min_interval_removes_tag_and_exits_worker(calls):
    removals = []
    reporter = BalenaTagReporter(
        tag_key=ACCURACY_TAG_KEY,
        device_uuid=DEVICE_UUID,
        client_factory=lambda: FakeClient(calls, removals=removals),
        min_interval_seconds=ACCURACY_MIN_INTERVAL_SECONDS,
    )
    try:
        assert reporter.is_worker_alive is False
        assert reporter.set_state("0") is True
        assert wait_for(lambda: len(calls) == 1)
        assert wait_for(lambda: not reporter.is_worker_alive)

        started = time.monotonic()
        assert reporter.clear_state() is True
        assert wait_for(lambda: len(removals) == 1)
        assert time.monotonic() - started < 2.0
        assert wait_for(lambda: not reporter.is_worker_alive)
        assert reporter.acknowledged_state is None

        # Duplicate clear_state is suppressed once removal is acknowledged.
        assert reporter.clear_state() is False
        assert len(removals) == 1
    finally:
        reporter.close()

    assert removals == [(DEVICE_UUID, ACCURACY_TAG_KEY)]


def test_worker_spawns_on_demand_and_exits_when_idle(calls):
    removals = []
    reporter = BalenaTagReporter(
        tag_key=ACCURACY_TAG_KEY,
        device_uuid=DEVICE_UUID,
        client_factory=lambda: FakeClient(calls, removals=removals),
    )
    try:
        assert reporter.is_worker_alive is False

        assert reporter.clear_state() is True
        assert wait_for(lambda: len(removals) == 1)
        assert wait_for(lambda: not reporter.is_worker_alive)

        assert reporter.set_state("2") is True
        assert wait_for(lambda: len(calls) == 1)
        assert wait_for(lambda: reporter.acknowledged_state == "2")
        assert wait_for(lambda: not reporter.is_worker_alive)
    finally:
        reporter.close()

    assert calls == [(DEVICE_UUID, ACCURACY_TAG_KEY, "2")]


def test_clear_state_retries_failures_before_exiting(calls):
    removals = []
    failures = [RuntimeError("offline"), RuntimeError("still offline")]
    reporter = BalenaTagReporter(
        tag_key=ACCURACY_TAG_KEY,
        device_uuid=DEVICE_UUID,
        client_factory=lambda: FakeClient(calls, failures=failures, removals=removals),
        clock=AdvancingClock(),
    )
    try:
        assert reporter.clear_state() is True
        assert wait_for(lambda: len(removals) == 3)
        assert wait_for(lambda: not reporter.is_worker_alive)
    finally:
        reporter.close()

    assert removals == [(DEVICE_UUID, ACCURACY_TAG_KEY)] * 3


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
