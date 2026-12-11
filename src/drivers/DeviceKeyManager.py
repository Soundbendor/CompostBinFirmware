"""
Manage per-device FastAPI credentials with one-time OpenBalena self-enrollment.

Credential lookup order:
1. ``FASTAPI_KEY`` environment variable (legacy fleet/device env vars or BLE override).
2. Persistent credential file ``<data_dir>/api_credentials.json`` (mode ``0o600``).
3. One-time enrollment against ``POST <endpoint>/api/auth/enroll`` authenticated
   with the fleet-injected ``BALENA_API_KEY`` and ``BALENA_DEVICE_UUID``.

Enrollment uses strict TLS certificate verification (``verify=True``) and an
inter-process file lock so ``AsyncPublisher`` and ``BluetoothDriver`` never race
to enroll the same device concurrently.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import tempfile
from time import monotonic
from typing import Any, Callable, Mapping

import httpx

CREDENTIALS_FILENAME = "api_credentials.json"
LOCK_FILENAME = "api_credentials.lock"
BME688_STATE_FILENAME = "bme688_state.txt"
CALIBRATION_DIRNAME = "calibration"
REALSENSE_EXTRINSICS_RELPATH = "calibration/realsense_extrinsics.json"
PROTECTED_DATA_FILES = frozenset(
    {
        CREDENTIALS_FILENAME,
        LOCK_FILENAME,
        BME688_STATE_FILENAME,
        CALIBRATION_DIRNAME,
        REALSENSE_EXTRINSICS_RELPATH,
    }
)

ENROLL_PATH = "/api/auth/enroll"
DEFAULT_TIMEOUT_SECONDS = 15.0
MIN_RETRY_INTERVAL_SECONDS = 30.0

FASTAPI_KEY_VARIABLE = "FASTAPI_KEY"
BALENA_API_KEY_VARIABLE = "BALENA_API_KEY"
BALENA_DEVICE_UUID_VARIABLE = "BALENA_DEVICE_UUID"


def _default_enroll_client_factory(timeout: float = DEFAULT_TIMEOUT_SECONDS) -> httpx.Client:
    """
    Create an HTTPS client for device enrollment with certificate verification
    strictly enabled so BALENA_API_KEY is never sent over an unverified channel.
    """
    return httpx.Client(verify=True, timeout=timeout)


class DeviceKeyManager:
    def __init__(
        self,
        data_dir: str = "../data",
        *,
        environ: Mapping[str, str] | None = None,
        client_factory: Callable[[], Any] | None = None,
        clock: Callable[[], float] = monotonic,
        retry_interval_seconds: float = MIN_RETRY_INTERVAL_SECONDS,
    ) -> None:
        self.data_dir = data_dir
        self._environ = environ
        self._client_factory = client_factory or _default_enroll_client_factory
        self._clock = clock
        self._retry_interval_seconds = retry_interval_seconds
        self._last_attempt_at: float | None = None
        self._warned_missing_config = False

    @property
    def credentials_path(self) -> str:
        return os.path.join(self.data_dir, CREDENTIALS_FILENAME)

    @property
    def lock_path(self) -> str:
        return os.path.join(self.data_dir, LOCK_FILENAME)

    def _source_env(self) -> Mapping[str, str]:
        return os.environ if self._environ is None else self._environ

    def load_cached_key(self) -> str | None:
        path = self.credentials_path
        if not os.path.isfile(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError) as exc:
            logging.warning(
                "Unable to read persisted FastAPI credentials (%s).",
                type(exc).__name__,
            )
            return None

        if not isinstance(payload, dict):
            return None
        key = payload.get("apiKey")
        if isinstance(key, str) and key.strip():
            return key.strip()
        return None

    def save_key(
        self,
        api_key: str,
        *,
        balena_uuid: str | None = None,
        device_id: str | None = None,
    ) -> None:
        clean_key = api_key.strip()
        if not clean_key:
            raise ValueError("api_key must not be empty")

        os.makedirs(self.data_dir, exist_ok=True)
        record: dict[str, Any] = {"apiKey": clean_key}
        if balena_uuid:
            record["balena_uuid"] = balena_uuid
        if device_id:
            record["deviceID"] = device_id

        fd, temp_path = tempfile.mkstemp(
            prefix=".api_credentials.", suffix=".tmp", dir=self.data_dir
        )
        try:
            os.chmod(temp_path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(record, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, self.credentials_path)
            os.chmod(self.credentials_path, 0o600)
        except Exception:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise

    def get_existing_key(self) -> str | None:
        env_key = (self._source_env().get(FASTAPI_KEY_VARIABLE) or "").strip()
        if env_key:
            return env_key
        return self.load_cached_key()

    def ensure_api_key(
        self,
        *,
        device_id: str,
        endpoint_url: str | None,
        force_retry: bool = False,
    ) -> str | None:
        existing = self.get_existing_key()
        if existing:
            return existing

        now = self._clock()
        if (
            not force_retry
            and self._last_attempt_at is not None
            and (now - self._last_attempt_at) < self._retry_interval_seconds
        ):
            return None

        env = self._source_env()
        balena_uuid = (env.get(BALENA_DEVICE_UUID_VARIABLE) or "").strip()
        balena_api_key = (env.get(BALENA_API_KEY_VARIABLE) or "").strip()
        clean_endpoint = (endpoint_url or "").strip().rstrip("/")

        missing = []
        if not balena_uuid:
            missing.append(BALENA_DEVICE_UUID_VARIABLE)
        if not balena_api_key:
            missing.append(BALENA_API_KEY_VARIABLE)
        if not clean_endpoint:
            missing.append("ENDPOINT/PORT")

        if missing:
            if not self._warned_missing_config:
                logging.warning(
                    "FastAPI self-enrollment disabled; missing configuration: %s",
                    ", ".join(missing),
                )
                self._warned_missing_config = True
            return None

        os.makedirs(self.data_dir, exist_ok=True)
        with open(self.lock_path, "a+", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                # Re-check inside lock in case a sibling process just enrolled.
                existing = self.get_existing_key()
                if existing:
                    return existing

                self._last_attempt_at = self._clock()
                return self._enroll_locked(
                    endpoint_url=clean_endpoint,
                    balena_uuid=balena_uuid,
                    balena_api_key=balena_api_key,
                    device_id=device_id,
                )
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def _enroll_locked(
        self,
        *,
        endpoint_url: str,
        balena_uuid: str,
        balena_api_key: str,
        device_id: str,
    ) -> str | None:
        url = f"{endpoint_url}{ENROLL_PATH}"
        headers = {
            "Authorization": f"Bearer {balena_api_key}",
            "Accept": "application/json",
        }
        payload = {
            "balena_uuid": balena_uuid,
            "deviceID": device_id,
        }

        client = self._client_factory()
        try:
            response = client.post(url, json=payload, headers=headers)
        except Exception as exc:
            logging.warning(
                "FastAPI device enrollment request failed (%s); will retry.",
                type(exc).__name__,
            )
            return None
        finally:
            close = getattr(client, "close", None)
            if callable(close):
                close()

        if response.status_code in (200, 201):
            try:
                body = response.json()
            except ValueError:
                logging.warning("FastAPI enrollment response was not valid JSON.")
                return None

            issued_key = body.get("apiKey") if isinstance(body, dict) else None
            if not isinstance(issued_key, str) or not issued_key.strip():
                logging.warning("FastAPI enrollment response missing apiKey.")
                return None

            self.save_key(
                issued_key,
                balena_uuid=balena_uuid,
                device_id=device_id,
            )
            logging.info("Successfully enrolled device and persisted FastAPI key.")
            return issued_key.strip()

        if response.status_code == 409:
            logging.error(
                "FastAPI enrollment rejected with HTTP 409 (device already has an "
                "active key on the server). Revoke the prior key before re-enrolling "
                "or supply FASTAPI_KEY explicitly."
            )
            return None

        logging.warning(
            "FastAPI device enrollment returned HTTP %d; will retry.",
            response.status_code,
        )
        return None
