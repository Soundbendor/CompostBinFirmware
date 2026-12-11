"""
Publishes device health state as an openBalena device tag.

The reporter owns a single worker thread so callers never block on the network.
Only the newest desired value is retained, and values that openBalena has already
acknowledged are suppressed. Reporting is best effort: every failure is retried
with exponential backoff and logged without credentials or raw request data, and
no failure is allowed to reach the caller.
"""

import logging
import os
import threading
from time import monotonic
from typing import Any, Callable
from urllib.parse import urlsplit

# Cross-repository contract: dashboards and fleet queries read these exact names.
TAG_KEY = "BME688_CALIBRATED_STATE"
ACCURACY_TAG_KEY = "BME688_IAQ_ACCURACY"
SERIAL_TAG_KEY = "RPI_SERIAL"
REALSENSE_HEALTH_TAG_KEY = "REALSENSE_HEALTH"
REALSENSE_EXTRINSICS_BACKUP_TAG_KEY = "REALSENSE_EXTRINSICS_BACKUP"

STATE_UNHEALTHY = "UNHEALTHY"
STATE_CALIBRATING = "CALIBRATING"
STATE_CALIBRATED = "CALIBRATED"
STATE_HEALTHY = "HEALTHY"
STATE_DEGRADED = "DEGRADED"

API_URL_VARIABLE = "BALENA_API_URL"
API_KEY_VARIABLE = "BALENA_API_KEY"
DEVICE_UUID_VARIABLE = "BALENA_DEVICE_UUID"

REQUIRED_VARIABLES = (API_URL_VARIABLE, API_KEY_VARIABLE, DEVICE_UUID_VARIABLE)

# The SDK documents this setting in milliseconds. TLS verification is left at
# the requests default; nothing here disables certificate checking.
SDK_TIMEOUT_MILLISECONDS = "5000"
SDK_TIMEOUT_SECONDS = 5.0

ACCURACY_MIN_INTERVAL_SECONDS = 60.0
RETRY_INITIAL_DELAY_SECONDS = 5.0
RETRY_MAX_DELAY_SECONDS = 300.0
LOG_THROTTLE_SECONDS = 60.0
SHUTDOWN_TIMEOUT_SECONDS = 10.0

_UNSET = object()
_REMOVE_TAG = object()


def _balena_host_from_api_url(api_url: str) -> str | None:
    """
    Reduce a configured API address to the host the balena SDK expects.

    The SDK builds ``api_endpoint`` as ``https://api.<balena_host>/``, so a
    leading ``api.`` label is removed. Both ``https://api.example.invalid`` and
    ``example.invalid`` therefore configure the same host.
    """

    candidate = api_url.strip()
    if not candidate:
        return None

    if "//" not in candidate:
        candidate = f"https://{candidate}"

    parsed = urlsplit(candidate)
    if not parsed.hostname:
        return None

    host = parsed.hostname
    if host.startswith("api."):
        host = host[len("api.") :]

    if not host:
        return None

    if parsed.port:
        return f"{host}:{parsed.port}"
    return host


class _TimedRequestsProxy:
    """
    balena-sdk 17.3.0 accepts a ``timeout`` setting but calls ``requests``
    without passing ``timeout=``, leaving socket reads unbounded. Wrap the
    SDK's ``requests`` module references so every HTTP call enforces a
    default timeout while preserving explicit overrides and TLS verification.
    """

    def __init__(self, wrapped: Any, timeout: float = SDK_TIMEOUT_SECONDS):
        self._wrapped = wrapped
        self._timeout = timeout

    def request(self, method: str, url: str, **kwargs: Any) -> Any:
        kwargs.setdefault("timeout", self._timeout)
        return self._wrapped.request(method, url, **kwargs)

    def get(self, url: str, **kwargs: Any) -> Any:
        kwargs.setdefault("timeout", self._timeout)
        return self._wrapped.get(url, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._wrapped, name)


def _ensure_sdk_timeouts(timeout: float = SDK_TIMEOUT_SECONDS) -> None:
    import balena.balena_auth as balena_auth
    import balena.pine as balena_pine

    for module in (balena_pine, balena_auth):
        if not isinstance(module.requests, _TimedRequestsProxy):
            module.requests = _TimedRequestsProxy(module.requests, timeout)


def _default_client_factory(api_host: str, api_key: str) -> Any:
    """
    Build a balena SDK client. Importing and constructing the SDK happens here
    so that a missing or broken dependency disables reporting instead of
    breaking the driver module import.
    """

    from balena import Balena

    _ensure_sdk_timeouts()
    client = Balena(
        {
            "balena_host": api_host,
            "timeout": SDK_TIMEOUT_MILLISECONDS,
            # Keep the API key in memory instead of writing ~/.balena/balena.cfg.
            "data_directory": False,
        }
    )
    client.auth.login_with_token(api_key)
    return client


def next_retry_delay(delay: float) -> float:
    """
    Double the retry delay, capped at the documented maximum.
    """

    return min(delay * 2, RETRY_MAX_DELAY_SECONDS)


class BalenaTagReporter:
    """
    Serialize device tag writes onto one worker thread.

    :param tag_key: Device tag name to publish
    :param device_uuid: UUID of the device that owns the tag
    :param client_factory: Callable returning an SDK client, injected by tests
    :param clock: Monotonic time source, injected by tests
    """

    def __init__(
        self,
        tag_key: str,
        device_uuid: str,
        client_factory: Callable[[], Any],
        clock: Callable[[], float] = monotonic,
        min_interval_seconds: float = 0.0,
    ):
        self._tag_key = tag_key
        self._device_uuid = device_uuid
        self._client_factory = client_factory
        self._clock = clock
        self._min_interval_seconds = max(float(min_interval_seconds), 0.0)

        self._condition = threading.Condition()
        self._desired_state: Any = _UNSET
        self._in_flight_state: Any = _UNSET
        # Never acknowledged in this process, so startup always republishes.
        self._acknowledged_state: Any = _UNSET
        self._sequence = 0
        self._stopping = False
        self._retire_when_settled = False
        self._worker_exited = False
        self._client_instance: Any | None = None
        self._last_failure_log: float | None = None
        self._last_write_time: float | None = None

        self._worker = self._start_worker()

    def _start_worker(self) -> threading.Thread:
        worker = threading.Thread(
            target=self._run,
            name=f"balena-tag-reporter-{self._tag_key.lower()}",
            daemon=True,
        )
        worker.start()
        return worker

    def _ensure_worker_locked(self) -> None:
        if self._worker_exited or not self._worker.is_alive():
            self._worker_exited = False
            self._worker = self._start_worker()

    """
    Build a reporter from the service environment, or return None and warn once
    when reporting is not configured.
    """

    @classmethod
    def from_environment(
        cls,
        tag_key: str = TAG_KEY,
        environ: dict | None = None,
        client_factory: Callable[[], Any] | None = None,
        clock: Callable[[], float] = monotonic,
        min_interval_seconds: float = 0.0,
        warn_on_missing: bool = True,
    ) -> "BalenaTagReporter | None":
        source = os.environ if environ is None else environ
        values = {
            name: (source.get(name) or "").strip() for name in REQUIRED_VARIABLES
        }
        missing = [name for name, value in values.items() if not value]

        if missing:
            if warn_on_missing:
                logging.warning(
                    "Balena device-tag reporting is disabled; missing configuration: %s",
                    ", ".join(missing),
                )
            return None

        api_host = _balena_host_from_api_url(values[API_URL_VARIABLE])
        if api_host is None:
            if warn_on_missing:
                logging.warning(
                    "Balena device-tag reporting is disabled; %s is not a usable API address",
                    API_URL_VARIABLE,
                )
            return None

        api_key = values[API_KEY_VARIABLE]
        factory = client_factory or (
            lambda: _default_client_factory(api_host, api_key)
        )

        return cls(
            tag_key=tag_key,
            device_uuid=values[DEVICE_UUID_VARIABLE],
            client_factory=factory,
            clock=clock,
            min_interval_seconds=min_interval_seconds,
        )

    @property
    def tag_key(self) -> str:
        return self._tag_key

    @property
    def acknowledged_state(self) -> str | None:
        with self._condition:
            return (
                self._acknowledged_state
                if isinstance(self._acknowledged_state, str)
                else None
            )

    @property
    def is_worker_alive(self) -> bool:
        with self._condition:
            return not self._worker_exited and self._worker.is_alive()

    """
    Queue a state for publication without contacting openBalena.

    Returns True when the state was queued for publication and False when the
    update was suppressed as an acknowledged or already queued duplicate.
    """

    def _current_target_state(self) -> Any:
        if self._desired_state is not _UNSET:
            return self._desired_state
        if self._in_flight_state is not _UNSET:
            return self._in_flight_state
        return self._acknowledged_state

    def set_state(self, state: str) -> bool:
        with self._condition:
            if self._stopping:
                return False
            if state == self._current_target_state():
                return False

            self._desired_state = state
            self._retire_when_settled = False
            self._sequence += 1
            self._ensure_worker_locked()
            self._condition.notify_all()
            return True

    """
    Queue removal of the device tag without contacting openBalena.

    When retire is True, the worker thread exits cleanly once the removal is
    acknowledged (and no newer state has been queued).
    """

    def clear_state(self, *, retire: bool = False) -> bool:
        with self._condition:
            if self._stopping:
                return False
            if self._current_target_state() is _REMOVE_TAG:
                if retire and not self._retire_when_settled:
                    self._retire_when_settled = True
                    self._condition.notify_all()
                return False

            self._desired_state = _REMOVE_TAG
            self._retire_when_settled = retire
            self._sequence += 1
            self._ensure_worker_locked()
            self._condition.notify_all()
            return True

    """
    Stop the worker. Any state that has not been published is dropped; the next
    process start derives the state again from initialization and saved
    calibration.
    """

    def close(self, timeout: float = SHUTDOWN_TIMEOUT_SECONDS) -> None:
        with self._condition:
            self._stopping = True
            self._condition.notify_all()
            worker = self._worker

        if worker.is_alive() and threading.current_thread() is not worker:
            worker.join(timeout)

    def _run(self) -> None:
        while True:
            with self._condition:
                while (
                    self._desired_state is _UNSET
                    and not self._stopping
                    and not self._retire_when_settled
                ):
                    self._condition.wait()
                if self._stopping or (
                    self._desired_state is _UNSET and self._retire_when_settled
                ):
                    self._worker_exited = True
                    return
                state = self._desired_state
                self._desired_state = _UNSET
                self._in_flight_state = state
                sequence = self._sequence

            self._publish_until_settled(state, sequence)

    def _wait_for_min_interval(self, sequence: int) -> bool:
        with self._condition:
            if self._min_interval_seconds <= 0.0 or self._last_write_time is None:
                return not self._stopping and self._sequence == sequence

            deadline = self._last_write_time + self._min_interval_seconds
            while (
                not self._stopping
                and self._sequence == sequence
                and self._clock() < deadline
            ):
                self._condition.wait(timeout=max(deadline - self._clock(), 0.0))

            return not self._stopping and self._sequence == sequence

    def _publish_until_settled(self, state: Any, sequence: int) -> None:
        if state is not _REMOVE_TAG and not self._wait_for_min_interval(sequence):
            with self._condition:
                self._in_flight_state = _UNSET
            return

        delay = RETRY_INITIAL_DELAY_SECONDS

        while True:
            try:
                if state is _REMOVE_TAG:
                    self._client().models.device.tags.remove(
                        self._device_uuid, self._tag_key
                    )
                else:
                    self._client().models.device.tags.set(
                        self._device_uuid, self._tag_key, state
                    )
            except Exception as error:
                self._log_failure(error)
                delay = self._wait_before_retry(delay, sequence)
                if delay is None:
                    with self._condition:
                        self._in_flight_state = _UNSET
                    return
                continue

            now = self._clock()
            with self._condition:
                self._in_flight_state = _UNSET
                self._last_write_time = None if state is _REMOVE_TAG else now
                # A newer state arrived while this request was in flight, so the
                # response cannot be treated as the current published value.
                if not self._stopping and self._sequence == sequence:
                    self._acknowledged_state = state

            if state is _REMOVE_TAG:
                logging.info("Removed Balena device tag %s", self._tag_key)
            else:
                logging.info("Reported Balena device tag %s=%s", self._tag_key, state)
            return

    """
    Wait out the backoff delay. Returns the next delay, or None when a newer
    state or shutdown supersedes this retry.
    """

    def _wait_before_retry(self, delay: float, sequence: int) -> float | None:
        with self._condition:
            deadline = self._clock() + delay
            while (
                not self._stopping
                and self._sequence == sequence
                and self._clock() < deadline
            ):
                self._condition.wait(timeout=max(deadline - self._clock(), 0.0))

            if self._stopping or self._sequence != sequence:
                return None

        return next_retry_delay(delay)

    def _client(self) -> Any:
        if self._client_instance is None:
            self._client_instance = self._client_factory()
        return self._client_instance

    """
    Log at most one failure per throttle window. Only the exception type is
    recorded so credentials and request payloads cannot reach the logs.
    """

    def _log_failure(self, error: Exception) -> None:
        now = self._clock()
        with self._condition:
            if (
                self._last_failure_log is not None
                and now - self._last_failure_log < LOG_THROTTLE_SECONDS
            ):
                return
            self._last_failure_log = now

        status_code = getattr(error, "status_code", None)
        if isinstance(status_code, int) and not isinstance(status_code, bool):
            detail = f"{type(error).__name__} HTTP {status_code}"
        else:
            detail = type(error).__name__

        logging.warning(
            "Reporting Balena device tag %s failed (%s); will retry",
            self._tag_key,
            detail,
        )
