"""Publishes and reads openBalena device tags over Pine v7 REST via httpx.

Callers use four module-level functions (``set_tag``, ``clear_tag``,
``write_tag``, and ``read_tag``) with no lifecycle management. Background writes
are coalesced per key on a single lazy per-PID daemon thread that closes its
HTTP client between retries, retries failures over a bounded ~8-minute window,
and exits automatically once idle.
"""

from __future__ import annotations

from collections.abc import Sequence
import logging
import os
import threading
from urllib.parse import urlsplit

import httpx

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

PINE_API_VERSION = "v7"
HTTP_TIMEOUT_SECONDS = 5.0
# 1 initial attempt + 5 retries spanning ~8 minutes covers boot-time Wi-Fi recovery.
RETRY_DELAYS_SECONDS: tuple[float, ...] = (5.0, 15.0, 45.0, 120.0, 300.0)

_MISSING = object()
_state_lock = threading.Lock()
_warned_pids: set[int] = set()
_device_id_cache: dict[tuple[str, str], int] = {}
_worker_lock = threading.Lock()
_worker_pid: int | None = None
_worker: _TagWorker | None = None


def _odata_quote(value: str) -> str:
    """Quotes a string literal for an OData ``$filter`` expression."""
    return "'" + value.replace("'", "''") + "'"


def _pine_base_url(api_url: str) -> str | None:
    """Normalizes ``BALENA_API_URL`` to ``https://api.<host>/v7``.

    Args:
        api_url: Configured openBalena API URL or bare hostname.

    Returns:
        Normalized Pine v7 base URL, or None if unusable.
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

    netloc = f"api.{host}:{parsed.port}" if parsed.port else f"api.{host}"
    return f"https://{netloc}/{PINE_API_VERSION}"


def _format_error(error: Exception) -> str:
    """Formats an exception without leaking tokens, URLs, or response bodies.

    Args:
        error: Exception raised during HTTP communication.

    Returns:
        Exception class name plus numeric HTTP status code if present.
    """
    response = getattr(error, "response", None)
    status = getattr(response, "status_code", getattr(error, "status_code", None))
    if isinstance(status, int) and not isinstance(status, bool):
        return f"{type(error).__name__} HTTP {status}"
    return type(error).__name__


def _warn_disabled_once(message: str, *args: object) -> None:
    pid = os.getpid()
    with _state_lock:
        if pid in _warned_pids:
            return
        _warned_pids.add(pid)
    logger.warning(message, *args)


def _resolve_env(*, warn: bool = True) -> tuple[str, str, str] | None:
    """Reads and validates required openBalena environment variables.

    Args:
        warn: Whether to log once per PID when configuration is missing or invalid.

    Returns:
        ``(base_url, api_key, device_uuid)`` tuple, or None when disabled.
    """
    values = {name: (os.getenv(name) or "").strip() for name in REQUIRED_VARIABLES}
    missing = [name for name, value in values.items() if not value]
    if missing:
        if warn:
            _warn_disabled_once(
                "Balena device-tag reporting is disabled; missing configuration: %s",
                ", ".join(missing),
            )
        return None

    base_url = _pine_base_url(values[API_URL_VARIABLE])
    if base_url is None:
        if warn:
            _warn_disabled_once(
                "Balena device-tag reporting is disabled; %s is not a usable API address",
                API_URL_VARIABLE,
            )
        return None

    return base_url, values[API_KEY_VARIABLE], values[DEVICE_UUID_VARIABLE]


def _default_client_factory(api_key: str) -> httpx.Client:
    """Builds a TLS-verified ``httpx.Client`` authenticated with ``api_key``.

    Args:
        api_key: Fleet API token sent in the ``Authorization`` header.

    Returns:
        Configured ``httpx.Client`` with strict TLS and bounded timeout.
    """
    return httpx.Client(
        verify=True,
        timeout=HTTP_TIMEOUT_SECONDS,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
        },
    )


def _resolve_device_id(client: httpx.Client, base_url: str, device_uuid: str) -> int:
    """Resolves and caches the numeric openBalena device ID for ``device_uuid``."""
    cache_key = (base_url, device_uuid)
    with _state_lock:
        cached = _device_id_cache.get(cache_key)
    if cached is not None:
        return cached

    response = client.get(
        f"{base_url}/device",
        params={"$filter": f"uuid eq {_odata_quote(device_uuid)}", "$select": "id"},
    )
    response.raise_for_status()
    rows = response.json().get("d") or []
    if not rows or "id" not in rows[0]:
        raise LookupError("openBalena device not found")

    device_id = int(rows[0]["id"])
    with _state_lock:
        _device_id_cache[cache_key] = device_id
    return device_id


def _is_unique_conflict(response: httpx.Response) -> bool:
    """Returns True for PineJS unique-constraint conflicts across API versions."""
    return response.status_code == 409 or (
        response.status_code == 400 and "unique" in response.text.lower()
    )


def _write_with_client(
    client: httpx.Client,
    base_url: str,
    device_id: int,
    key: str,
    value: str | None,
) -> None:
    """Creates, updates (on unique conflict), or removes a tag via Pine v7."""
    tag_filter = f"device eq {device_id} and tag_key eq {_odata_quote(key)}"
    if value is None:
        response = client.delete(
            f"{base_url}/device_tag",
            params={"$filter": tag_filter},
        )
        response.raise_for_status()
        return

    response = client.post(
        f"{base_url}/device_tag",
        json={"device": device_id, "tag_key": key, "value": value},
    )
    if _is_unique_conflict(response):
        response = client.patch(
            f"{base_url}/device_tag",
            params={"$filter": tag_filter},
            json={"value": value},
        )
    response.raise_for_status()


def _log_success(key: str, value: str | None) -> None:
    if value is None:
        logger.info("Removed Balena device tag %s", key)
    else:
        logger.info("Reported Balena device tag %s=%s", key, value)


def read_tag(key: str) -> str | None:
    """Reads one device tag synchronously from openBalena.

    Args:
        key: Device tag name to read.

    Returns:
        Trimmed tag value if present and non-empty, otherwise None. Never raises.
    """
    resolved = _resolve_env(warn=False)
    if resolved is None:
        return None
    base_url, api_key, device_uuid = resolved

    try:
        with _default_client_factory(api_key) as client:
            device_id = _resolve_device_id(client, base_url, device_uuid)
            response = client.get(
                f"{base_url}/device_tag",
                params={
                    "$filter": f"device eq {device_id} and tag_key eq {_odata_quote(key)}",
                    "$select": "value",
                },
            )
            response.raise_for_status()
            rows = response.json().get("d") or []
            if rows:
                raw_value = rows[0].get("value")
                if isinstance(raw_value, str) and raw_value.strip():
                    return raw_value.strip()
    except Exception as error:  # noqa: BLE001
        logger.warning(
            "Unable to read Balena device tag %s (%s)",
            key,
            _format_error(error),
        )
    return None


def write_tag(key: str, value: str | None) -> bool:
    """Writes or removes one device tag synchronously (single attempt).

    Args:
        key: Device tag name to modify.
        value: Tag value to set, or None to delete the tag.

    Returns:
        True if openBalena acknowledged the change, otherwise False. Never raises.
    """
    resolved = _resolve_env(warn=True)
    if resolved is None:
        return False
    base_url, api_key, device_uuid = resolved

    try:
        with _default_client_factory(api_key) as client:
            device_id = _resolve_device_id(client, base_url, device_uuid)
            _write_with_client(client, base_url, device_id, key, value)
    except Exception as error:  # noqa: BLE001
        logger.warning(
            "Writing Balena device tag %s failed (%s)",
            key,
            _format_error(error),
        )
        return False

    _log_success(key, value)
    return True


class _TagWorker:
    """Coalescing single-thread background writer with bounded retries."""

    def __init__(
        self,
        *,
        retry_delays: Sequence[float] = RETRY_DELAYS_SECONDS,
    ) -> None:
        self._retry_delays = tuple(retry_delays)
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._desired: dict[str, str | None] = {}
        self._dirty: set[str] = set()
        self._active = False

    @property
    def is_active(self) -> bool:
        """Whether the background drain thread is currently running."""
        with self._lock:
            return self._active

    def submit(self, key: str, value: str | None) -> bool:
        """Queues the latest value for ``key`` and starts the drain thread if idle."""
        with self._lock:
            if self._desired.get(key, _MISSING) == value:
                return False
            # Enqueue new tag key.
            self._desired[key] = value
            self._dirty.add(key)
            self._wake.set()
            # If http worker thread is not currently online, spawn it.
            if not self._active:
                self._active = True
                try:
                    threading.Thread(
                        target=self._drain,
                        name="balena-tag",
                        daemon=True,
                    ).start()
                except Exception:
                    self._active = False
                    raise
            return True

    def _drain(self) -> None:
        """Submit HTTP requests to write tags to server sequentially."""
        try:
            while True:
                with self._lock:
                    if not self._dirty:
                        self._active = False
                        return
                    key = next(iter(self._dirty))
                    value = self._desired[key]

                if self._deliver(key, value):
                    with self._lock:
                        if self._desired.get(key, _MISSING) == value:
                            self._dirty.discard(key)
        # Set inactive flag before exiting thread.
        finally:
            with self._lock:
                self._active = False

    def _deliver(self, key: str, value: str | None) -> bool:
        """Returns True when acked or retries exhausted; False if superseded."""
        for attempt, delay in enumerate((*self._retry_delays, None), start=1):
            # Clear before calling write_tag so a concurrent submit() never loses its wakeup.
            self._wake.clear()
            if write_tag(key, value):
                return True
            with self._lock:
                if self._desired.get(key, _MISSING) != value:
                    return False
            if delay is None:
                logger.warning(
                    "Giving up on Balena device tag %s after %d attempts",
                    key,
                    attempt,
                )
                return True
            self._wake.wait(delay)
            with self._lock:
                if self._desired.get(key, _MISSING) != value:
                    return False
        return True


def set_tag(key: str, value: str | None) -> None:
    """Queues a tag update (or None to delete) without blocking.

    Args:
        key: Device tag name to update.
        value: Desired tag value, or None to delete the tag.
    """
    global _worker, _worker_pid
    try:
        if _resolve_env(warn=True) is None:
            return
        pid = os.getpid()
        with _worker_lock:
            # If HTTP tag worker thread is not already live, spawn it.
            if _worker is None or _worker_pid != pid:
                _worker = _TagWorker()
                _worker_pid = pid
            worker = _worker
        # Submit key for queueing
        worker.submit(key, value)
    except Exception as error:  # noqa: BLE001
        logger.error(
            "Unexpected error queueing Balena tag %s (%s)",
            key,
            type(error).__name__,
        )


def clear_tag(key: str) -> None:
    """Queues removal of a device tag without blocking.

    Args:
        key: Device tag name to remove.
    """
    set_tag(key, None)


def _reset_for_tests() -> None:
    """Clears per-process caches, warning latch, and active worker reference."""
    global _worker, _worker_pid
    with _state_lock:
        _warned_pids.clear()
        _device_id_cache.clear()
    with _worker_lock:
        _worker = None
        _worker_pid = None
