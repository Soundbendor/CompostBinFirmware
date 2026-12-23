"""Publishes device health state as an openBalena device tag.

The reporter spawns an on-demand worker thread when an update is queued and lets
the thread exit automatically once openBalena acknowledges the latest value, so
callers never block on the network and idle reporters keep no threads alive.
Only the newest desired value is retained, and values that openBalena has
already acknowledged are suppressed. Reporting is best effort: every failure is
retried with exponential backoff and logged without credentials or raw request
data, and no failure is allowed to reach the caller.
"""

import logging
import os
import threading
from collections.abc import Callable, Mapping
from time import monotonic
from typing import Any
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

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
SHUTDOWN_TIMEOUT_SECONDS = 10.0

_UNSET = object()
_REMOVE_TAG = object()


def _balena_host_from_api_url(api_url: str) -> str | None:
    """Reduces a configured API address to the host expected by the balena SDK.

    The SDK builds `api_endpoint` as `https://api.<balena_host>/`, so a leading
    `api.` label is removed. Both `https://api.example.invalid` and
    `example.invalid` therefore configure the same host.

    Args:
        api_url: Configured API URL or bare hostname.

    Returns:
        Normalized host (including port if present), or None if unusable.
    """
    candidate = api_url.strip()
    if not candidate:
        return None

    if "//" not in candidate:
        candidate = f"https://{candidate}"

    parsed = urlsplit(candidate)
    if not parsed.hostname:
        return None

    host = parsed.hostname.removeprefix("api.")

    if not host:
        return None

    if parsed.port:
        return f"{host}:{parsed.port}"
    return host


class _TimedRequestsProxy:
    """Wraps balena SDK `requests` modules to enforce a default HTTP timeout.

    `balena-sdk` 17.3.0 accepts a `timeout` setting but calls `requests` without
    passing `timeout=`, leaving socket reads unbounded. This proxy injects a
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
    from balena import balena_auth, pine

    for module in (pine, balena_auth):
        if not isinstance(module.requests, _TimedRequestsProxy):
            module.requests = _TimedRequestsProxy(  # ty: ignore[invalid-assignment]
                module.requests, timeout
            )


def _default_client_factory(api_host: str, api_key: str) -> Any:
    """Builds a balena SDK client with lazy imports and enforced HTTP timeouts.

    Importing and constructing the SDK happens here so that a missing or broken
    dependency disables reporting instead of breaking driver module imports.

    Args:
        api_host: Normalized openBalena host (without a leading `api.` label).
        api_key: Fleet API key used to authenticate the client in memory.

    Returns:
        An authenticated `balena.Balena` SDK client instance.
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
    """Doubles the retry delay, capped at `RETRY_MAX_DELAY_SECONDS`.

    Args:
        delay: Current retry delay in seconds.

    Returns:
        Next backoff delay in seconds.
    """
    return min(delay * 2, RETRY_MAX_DELAY_SECONDS)


class BalenaTagReporter:
    """Publishes device tag updates on an on-demand worker thread that exits when idle."""

    def __init__(
        self,
        tag_key: str,
        device_uuid: str,
        client_factory: Callable[[], Any],
        clock: Callable[[], float] = monotonic,
        min_interval_seconds: float = 0.0,
    ):
        """Initializes the reporter without starting a background thread.

        Args:
            tag_key: Device tag name to publish.
            device_uuid: UUID of the device that owns the tag.
            client_factory: Zero-argument callable returning an SDK client.
            clock: Monotonic time source, injectable for deterministic tests.
            min_interval_seconds: Minimum interval in seconds between successive
                tag writes; rapid updates within this window coalesce to the
                latest value.
        """
        self._tag_key = tag_key
        self._device_uuid = device_uuid
        self._client_factory = client_factory
        self._clock = clock
        self._min_interval_seconds = max(float(min_interval_seconds), 0.0)

        self._condition = threading.Condition()
        self._target: Any = _UNSET
        # Never acknowledged in this process, so startup always republishes.
        self._acknowledged: Any = _UNSET
        self._stopping = False
        self._worker: threading.Thread | None = None
        self._client: Any | None = None
        self._last_write_time: float | None = None

    @classmethod
    def from_environment(
        cls,
        tag_key: str = TAG_KEY,
        *,
        min_interval_seconds: float = 0.0,
        environ: Mapping[str, str] | None = None,
    ) -> BalenaTagReporter | None:
        """Builds a reporter from service environment variables.

        Logs a warning and returns None when required variables are absent or
        `BALENA_API_URL` is unusable.

        Args:
            tag_key: Device tag name to publish.
            min_interval_seconds: Minimum interval in seconds between successive
                tag writes.
            environ: Optional environment mapping; defaults to `os.environ`.

        Returns:
            A configured `BalenaTagReporter`, or None when reporting is disabled.
        """
        source = os.environ if environ is None else environ
        values = {name: (source.get(name) or "").strip() for name in REQUIRED_VARIABLES}
        missing = [name for name, value in values.items() if not value]

        if missing:
            logger.warning(
                "Balena device-tag reporting for %s is disabled; missing configuration: %s",
                tag_key,
                ", ".join(missing),
            )
            return None

        api_host = _balena_host_from_api_url(values[API_URL_VARIABLE])
        if api_host is None:
            logger.warning(
                "Balena device-tag reporting for %s is disabled; %s is not a usable API address",
                tag_key,
                API_URL_VARIABLE,
            )
            return None

        api_key = values[API_KEY_VARIABLE]
        return cls(
            tag_key=tag_key,
            device_uuid=values[DEVICE_UUID_VARIABLE],
            client_factory=lambda: _default_client_factory(api_host, api_key),
            min_interval_seconds=min_interval_seconds,
        )

    @property
    def tag_key(self) -> str:
        """Device tag key managed by this reporter."""
        return self._tag_key

    @property
    def acknowledged_state(self) -> str | None:
        """Most recent tag value acknowledged by openBalena, if any."""
        with self._condition:
            return self._acknowledged if isinstance(self._acknowledged, str) else None

    @property
    def is_worker_alive(self) -> bool:
        """Whether a background publishing worker thread is currently active."""
        with self._condition:
            return self._worker is not None and self._worker.is_alive()

    def set_state(self, state: str) -> bool:
        """Queues a tag value for publication without contacting openBalena.

        Args:
            state: Desired tag value to publish.

        Returns:
            True if the value was queued for publication, or False if the
            reporter is stopping or the value duplicates the current target.
        """
        return self._enqueue(state)

    def clear_state(self) -> bool:
        """Queues removal of the device tag without contacting openBalena.

        Returns:
            True if tag removal was newly queued, or False if the reporter is
            stopping or removal is already pending/acknowledged.
        """
        return self._enqueue(_REMOVE_TAG)

    def close(self, timeout: float = SHUTDOWN_TIMEOUT_SECONDS) -> None:
        """Stops any active worker thread and waits up to `timeout` seconds for exit.

        Any unpublished state is dropped; the next process start derives the
        state again from initialization and saved calibration.

        Args:
            timeout: Maximum time in seconds to wait for the worker to join.
        """
        with self._condition:
            self._stopping = True
            self._condition.notify_all()
            worker = self._worker

        if (
            worker is not None
            and worker.is_alive()
            and threading.current_thread() is not worker
        ):
            worker.join(timeout)

    def _enqueue(self, target: Any) -> bool:
        with self._condition:
            if self._stopping or target == self._target:
                return False

            self._target = target
            if self._worker is None:
                worker = threading.Thread(
                    target=self._run,
                    name=f"balena-tag-reporter-{self._tag_key.lower()}",
                    daemon=True,
                )
                self._worker = worker
                try:
                    worker.start()
                except Exception:
                    self._worker = None
                    raise
            self._condition.notify_all()
            return True

    def _wait_while_target(self, target: Any, deadline: float) -> bool:
        with self._condition:
            while (
                not self._stopping
                and self._target == target
                and self._clock() < deadline
            ):
                self._condition.wait(timeout=max(deadline - self._clock(), 0.0))
            return not self._stopping and self._target == target

    def _run(self) -> None:
        delay = RETRY_INITIAL_DELAY_SECONDS
        while True:
            with self._condition:
                if self._stopping or self._target == self._acknowledged:
                    self._worker = None
                    return
                target = self._target

            if (
                target is not _REMOVE_TAG
                and self._min_interval_seconds > 0.0
                and self._last_write_time is not None
                and not self._wait_while_target(
                    target, self._last_write_time + self._min_interval_seconds
                )
            ):
                delay = RETRY_INITIAL_DELAY_SECONDS
                continue

            with self._condition:
                if self._stopping or self._target != target:
                    delay = RETRY_INITIAL_DELAY_SECONDS
                    continue
                # Once we attempt a write, the previously acknowledged value
                # can no longer be assumed to match openBalena.
                self._acknowledged = _UNSET

            try:
                if self._client is None:
                    self._client = self._client_factory()
                if target is _REMOVE_TAG:
                    self._client.models.device.tags.remove(
                        self._device_uuid, self._tag_key
                    )
                else:
                    self._client.models.device.tags.set(
                        self._device_uuid, self._tag_key, target
                    )
            except Exception as error:  # noqa: BLE001
                self._log_failure(error)
                if self._wait_while_target(target, self._clock() + delay):
                    delay = next_retry_delay(delay)
                else:
                    delay = RETRY_INITIAL_DELAY_SECONDS
                continue

            delay = RETRY_INITIAL_DELAY_SECONDS
            self._last_write_time = None if target is _REMOVE_TAG else self._clock()
            with self._condition:
                if not self._stopping and self._target == target:
                    self._acknowledged = target

            if target is _REMOVE_TAG:
                logger.info("Removed Balena device tag %s", self._tag_key)
            else:
                logger.info("Reported Balena device tag %s=%s", self._tag_key, target)

    def _log_failure(self, error: Exception) -> None:
        """Logs a publishing failure without leaking credentials or payloads.

        Only the exception type (and numeric HTTP status code, if present) is
        recorded so credentials and request payloads cannot reach the logs.

        Args:
            error: Exception raised by the SDK client or transport layer.
        """
        status_code = getattr(error, "status_code", None)
        if isinstance(status_code, int) and not isinstance(status_code, bool):
            detail = f"{type(error).__name__} HTTP {status_code}"
        else:
            detail = type(error).__name__

        logger.warning(
            "Reporting Balena device tag %s failed (%s); will retry",
            self._tag_key,
            detail,
        )
