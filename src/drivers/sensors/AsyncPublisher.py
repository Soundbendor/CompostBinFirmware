"""
Will Richards, Oregon State University, 2024

Handles the asynchronous transcription of audio data and the subsequent API request.
"""

from __future__ import annotations

import json
import logging
import os
import random
import tempfile
from multiprocessing import Queue
from queue import Empty
from time import monotonic, sleep
from typing import Any, Callable

from drivers.DriverBase import DriverBase
from drivers.sensors.AudioTranscriber import AudioTranscriber
from helpers import RequestHandler

CACHE_PATH = "../data/cachedData.dat"
REQUIRED_FILE_KEYS = (
    "colorImage",
    "depthImage",
    "heatmapImage",
    "topologyMap",
    "voiceRecording",
)

DEFAULT_QUEUE_POLL_TIMEOUT_SECONDS = 1.0
DEFAULT_RETRY_BASE_SECONDS = 5.0
DEFAULT_RETRY_MAX_SECONDS = 300.0
DEFAULT_AUTH_BACKOFF_BASE_SECONDS = 60.0
DEFAULT_AUTH_BACKOFF_MAX_SECONDS = 900.0
DEFAULT_JITTER_RATIO = 0.2
DEFAULT_MAX_TRANSCRIPTION_ATTEMPTS = 5

STATUS_PENDING = "pending"
STATUS_AUTH_BLOCKED = "auth_blocked"
STATUS_DEAD_LETTER = "dead_letter"

AUTH_ERROR_STATUS_CODES = frozenset({401, 403})
RETRYABLE_CLIENT_STATUS_CODES = frozenset({408, 429})


def classify_upload_failure(response_code: int, response_str: str = "") -> str:
    """
    Classify a failed scan upload response:
      - ``"auth_blocked"``: HTTP 401/403 or missing FastAPI key.
      - ``"terminal"``: non-retryable 4xx client/schema errors (e.g. 400, 422).
      - ``"retryable"``: 5xx, 408, 429, network/transport errors (-1), or other transient failures.
    """
    if response_code in AUTH_ERROR_STATUS_CODES:
        return "auth_blocked"
    if response_code == -1 and "Missing FastAPI key" in (response_str or ""):
        return "auth_blocked"
    if (
        400 <= response_code < 500
        and response_code not in RETRYABLE_CLIENT_STATUS_CODES
    ):
        return "terminal"
    return "retryable"


class AsyncPublisher(DriverBase):
    """
    Create a new instance of the async publisher.

    :param dataQueue: A queue of tuples of (uid, fileNameDict, dataPacketDict, failedOnce)
    """

    def __init__(
        self,
        dataQueue: Queue,
        *,
        cache_path: str = CACHE_PATH,
        queue_poll_timeout: float = DEFAULT_QUEUE_POLL_TIMEOUT_SECONDS,
        retry_base_seconds: float = DEFAULT_RETRY_BASE_SECONDS,
        retry_max_seconds: float = DEFAULT_RETRY_MAX_SECONDS,
        auth_backoff_base_seconds: float = DEFAULT_AUTH_BACKOFF_BASE_SECONDS,
        auth_backoff_max_seconds: float = DEFAULT_AUTH_BACKOFF_MAX_SECONDS,
        jitter_ratio: float = DEFAULT_JITTER_RATIO,
        max_transcription_attempts: int | None = DEFAULT_MAX_TRANSCRIPTION_ATTEMPTS,
        clock: Callable[[], float] = monotonic,
        jitter_fn: Callable[[float, float], float] = random.uniform,
    ):
        super().__init__("AsyncPublisher")
        self.requests = RequestHandler()
        # Native model objects cannot be pickled for Python 3.14's forkserver.
        # Load the model after ThreadedDriver starts this driver's process.
        self.transcriber = None
        self.dataQueue = dataQueue
        self.cache_path = cache_path
        self.queue_poll_timeout = max(0.0, float(queue_poll_timeout))
        self.retry_base_seconds = max(0.0, float(retry_base_seconds))
        self.retry_max_seconds = max(self.retry_base_seconds, float(retry_max_seconds))
        self.auth_backoff_base_seconds = max(0.0, float(auth_backoff_base_seconds))
        self.auth_backoff_max_seconds = max(
            self.auth_backoff_base_seconds, float(auth_backoff_max_seconds)
        )
        self.jitter_ratio = max(0.0, min(1.0, float(jitter_ratio)))
        self.max_transcription_attempts = max_transcription_attempts
        self._clock = clock
        self._jitter_fn = jitter_fn

        self.lastTranscription = ""
        self.isConnected = True
        self.cachedQueue: dict[str, dict[str, Any]] = {}
        self._pending: dict[str, dict[str, Any]] = {}
        self._offline_attempts = 0
        self._next_heartbeat_at = 0.0

        # Initialize to impossible response code
        self.lastResponseCode = -255

    def initialize(self):
        """Initialize the asynchronous transcription and offline queue state."""
        if os.path.exists(self.cache_path):
            with open(self.cache_path, "r+", encoding="utf-8") as file:
                try:
                    loaded_data = json.load(file)
                except json.JSONDecodeError:
                    logging.error("Failed to load cached data file.")
                    file.seek(0)
                    json.dump({}, file)
                    file.truncate()
                    loaded_data = {}

            if not isinstance(loaded_data, dict):
                logging.error("Cached data file did not contain a JSON object.")
                loaded_data = {}
                self.cachedQueue = {}
                self._persist_cache()
            else:
                self.cachedQueue = loaded_data

            now = self._clock()
            dirty = False
            for uid, entry in list(self.cachedQueue.items()):
                if (
                    not isinstance(entry, dict)
                    or not isinstance(entry.get("fileNames"), dict)
                    or not isinstance(entry.get("data"), dict)
                ):
                    logging.error(
                        "Malformed cached scan entry %s; marking as dead-letter.", uid
                    )
                    self.cachedQueue[uid] = {
                        "fileNames": entry.get("fileNames", {})
                        if isinstance(entry, dict)
                        else {},
                        "data": entry.get("data", {})
                        if isinstance(entry, dict)
                        else {},
                        "transcribed": True,
                        "status": STATUS_DEAD_LETTER,
                        "lastError": "Malformed cached entry",
                    }
                    dirty = True
                    continue

                if "transcribed" not in entry:
                    entry["transcribed"] = self._infer_transcribed(entry["data"])

                status = entry.get("status", STATUS_PENDING)
                if status == STATUS_DEAD_LETTER:
                    continue

                self._pending[uid] = {
                    "uid": uid,
                    "attempts": 0,
                    "transcription_attempts": 0,
                    "next_attempt_at": now,
                    "status": status,
                    "failed_api_key": None,
                }

            if dirty:
                self._persist_cache()

        try:
            self._initialize_transcriber()
        except Exception:
            # Keep the worker alive; a later scan can retry model initialization.
            logging.exception("Unable to initialize the transcription model")

    def _initialize_transcriber(self):
        if self.transcriber is None:
            self.transcriber = AudioTranscriber()
        self.data[self.moduleName]["data"]["initialized"].value = 1

    def _persist_cache(self) -> None:
        cache_dir = os.path.dirname(self.cache_path) or "."
        os.makedirs(cache_dir, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(
            prefix=".cachedData.", suffix=".tmp", dir=cache_dir
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self.cachedQueue, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, self.cache_path)
        except Exception:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise

    @staticmethod
    def _is_user_triggered(data: dict[str, Any]) -> bool:
        try:
            return bool(data["DriverManager"]["data"]["userTrigger"])
        except (KeyError, TypeError):
            return False

    @classmethod
    def _infer_transcribed(cls, data: dict[str, Any]) -> bool:
        if not cls._is_user_triggered(data):
            return True
        try:
            existing = data["SoundController"]["data"].get("TranscribedText", "")
        except (KeyError, TypeError, AttributeError):
            return False
        return isinstance(existing, str) and bool(existing.strip())

    @staticmethod
    def _missing_media_files(file_names: dict[str, Any]) -> list[str]:
        missing = []
        for key in REQUIRED_FILE_KEYS:
            path = file_names.get(key)
            if not isinstance(path, str) or not path or not os.path.isfile(path):
                missing.append(key)
        return missing

    def _compute_backoff(self, attempts: int, base: float, maximum: float) -> float:
        exponent = max(0, attempts - 1)
        raw = min(maximum, base * (2**exponent))
        low = max(0.0, 1.0 - self.jitter_ratio)
        high = 1.0 + self.jitter_ratio
        jitter = self._jitter_fn(low, high)
        return max(0.0, raw * jitter)

    def _ingest_item(self, item: tuple[Any, ...], now: float) -> bool:
        uid, file_names, data, _failed_once = item
        dirty = False
        if uid not in self.cachedQueue:
            self.cachedQueue[uid] = {
                "fileNames": file_names,
                "data": data,
                "transcribed": not self._is_user_triggered(data),
                "status": STATUS_PENDING,
            }
            dirty = True

        entry = self.cachedQueue[uid]
        if uid not in self._pending and entry.get("status") != STATUS_DEAD_LETTER:
            next_at = now
            if not self.isConnected and self._next_heartbeat_at > now:
                next_at = self._next_heartbeat_at
            self._pending[uid] = {
                "uid": uid,
                "attempts": 0,
                "transcription_attempts": 0,
                "next_attempt_at": next_at,
                "status": entry.get("status", STATUS_PENDING),
                "failed_api_key": None,
            }
        return dirty

    def _drain_new_items(self) -> bool:
        now = self._clock()
        dirty = False
        while True:
            try:
                item = self.dataQueue.get_nowait()
            except Empty:
                break
            if self._ingest_item(item, now):
                dirty = True
        if dirty:
            self._persist_cache()
        return dirty

    def _refresh_auth_if_changed(self, now: float) -> None:
        auth_blocked_uids = [
            uid
            for uid, state in self._pending.items()
            if state["status"] == STATUS_AUTH_BLOCKED
        ]
        if not auth_blocked_uids:
            return

        update_creds = getattr(self.requests, "updateAPICreds", None)
        if callable(update_creds):
            update_creds()

        current_key = getattr(self.requests, "apiKey", None)
        if not current_key:
            return

        dirty = False
        for uid in auth_blocked_uids:
            state = self._pending[uid]
            if current_key != state["failed_api_key"]:
                state["status"] = STATUS_PENDING
                state["attempts"] = 0
                state["next_attempt_at"] = now
                state["failed_api_key"] = None
                if self.cachedQueue[uid].get("status") != STATUS_PENDING:
                    self.cachedQueue[uid]["status"] = STATUS_PENDING
                    dirty = True
        if dirty:
            self._persist_cache()

    def _next_due_uid(self, now: float) -> str | None:
        best_uid: str | None = None
        best_time: float | None = None
        for uid, state in self._pending.items():
            due_at = state["next_attempt_at"]
            if due_at <= now and (best_time is None or due_at < best_time):
                best_uid = uid
                best_time = due_at
        return best_uid

    def _mark_dead_letter(self, uid: str, *, response_code: int, reason: str) -> None:
        self._pending.pop(uid, None)
        entry = self.cachedQueue.get(uid)
        if entry is None:
            return
        entry["status"] = STATUS_DEAD_LETTER
        entry["lastResponseCode"] = response_code
        entry["lastError"] = reason
        self._persist_cache()

    def _schedule_retry(self, uid: str, state: dict[str, Any]) -> float:
        state["attempts"] += 1
        delay = self._compute_backoff(
            state["attempts"], self.retry_base_seconds, self.retry_max_seconds
        )
        state["next_attempt_at"] = self._clock() + delay
        state["status"] = STATUS_PENDING
        entry = self.cachedQueue.get(uid)
        if entry is not None and entry.get("status") != STATUS_PENDING:
            entry["status"] = STATUS_PENDING
            self._persist_cache()
        return delay

    def _defer_for_offline(self, now: float) -> float:
        self._offline_attempts += 1
        delay = self._compute_backoff(
            self._offline_attempts, self.retry_base_seconds, self.retry_max_seconds
        )
        next_try = now + delay
        self._next_heartbeat_at = next_try
        for state in self._pending.values():
            if state["status"] != STATUS_AUTH_BLOCKED and state["next_attempt_at"] < next_try:
                state["next_attempt_at"] = next_try
        return delay

    def _flash_led(self, event_name: str) -> None:
        if (
            "LEDDriver" in self.data
            and self.data["LEDDriver"]["data"]["initialized"].value == 1
            and not self.data["LEDDriver"]["events"]["CAMERA"][0].is_set()
        ):
            self.data["LEDDriver"]["events"][event_name][0].set()
            sleep(2)
            self.data["LEDDriver"]["events"]["NONE"][0].set()

    def _process_item(self, uid: str) -> None:
        entry = self.cachedQueue[uid]
        state = self._pending[uid]
        file_names = entry["fileNames"]
        data = entry["data"]

        missing_keys = self._missing_media_files(file_names)
        if missing_keys:
            reason = f"Missing required media files: {', '.join(missing_keys)}"
            logging.error(
                "Dead-lettering scan %s without deleting remaining media: %s",
                uid,
                reason,
            )
            self._mark_dead_letter(uid, response_code=-1, reason=reason)
            return

        if not self.isConnected:
            now = self._clock()
            if now < self._next_heartbeat_at:
                state["next_attempt_at"] = self._next_heartbeat_at
                return

            self.isConnected = bool(self.requests.sendHeartbeat())
            if not self.isConnected:
                delay = self._defer_for_offline(self._clock())
                logging.info(
                    "Server unreachable; deferring %d queued scan(s) for %.1fs.",
                    len(self._pending),
                    delay,
                )
                return

            self._offline_attempts = 0
            self._next_heartbeat_at = 0.0

        user_trigger = self._is_user_triggered(data)
        if user_trigger and not entry.get("transcribed", False):
            try:
                self._initialize_transcriber()
            except Exception:
                delay = self._schedule_retry(uid, state)
                logging.exception(
                    "Transcription model initialization failed for scan %s; retrying in %.1fs",
                    uid,
                    delay,
                )
                return

            try:
                transcription = self.transcriber.transcribe(
                    file_names["voiceRecording"]
                )
            except FileNotFoundError as exc:
                reason = f"Missing voice recording: {exc}"
                logging.error(
                    "Dead-lettering scan %s without deleting remaining media: %s",
                    uid,
                    reason,
                )
                self._mark_dead_letter(uid, response_code=-1, reason=reason)
                return
            except Exception as exc:
                state["transcription_attempts"] += 1
                if (
                    self.max_transcription_attempts is not None
                    and state["transcription_attempts"]
                    >= self.max_transcription_attempts
                ):
                    reason = (
                        f"Transcription failed after "
                        f"{state['transcription_attempts']} attempts: "
                        f"{type(exc).__name__}"
                    )
                    logging.exception(
                        "Dead-lettering scan %s after repeated transcription failures",
                        uid,
                    )
                    self._mark_dead_letter(uid, response_code=-1, reason=reason)
                    return

                delay = self._schedule_retry(uid, state)
                logging.exception(
                    "Transcription failed for scan %s; retaining scan for retry in %.1fs",
                    uid,
                    delay,
                )
                return

            self.lastTranscription = transcription
            data.setdefault("SoundController", {}).setdefault("data", {})[
                "TranscribedText"
            ] = transcription
            entry["transcribed"] = True
            self._persist_cache()

        try:
            request_success, response_code, response_str = (
                self.requests.sendAPIRequest(file_names, data)
            )
        except FileNotFoundError as exc:
            reason = f"Missing media file during upload: {exc}"
            logging.error(
                "Dead-lettering scan %s without deleting remaining media: %s",
                uid,
                reason,
            )
            self._mark_dead_letter(uid, response_code=-1, reason=reason)
            return

        if request_success:
            self._pending.pop(uid, None)
            self.cachedQueue.pop(uid, None)
            self._persist_cache()

            for path in file_names.values():
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass

            self.isConnected = True
            self._offline_attempts = 0
            self._next_heartbeat_at = 0.0
            self.lastResponseCode = response_code
            self._flash_led("DONE")
            return

        failure_kind = classify_upload_failure(response_code, response_str)

        if failure_kind == "terminal":
            reason = (
                f"HTTP {response_code}: {response_str}"
                if response_code >= 0
                else str(response_str)
            )
            logging.error(
                "Terminal upload failure for scan %s (HTTP %s); moving to dead-letter "
                "without deleting local media.",
                uid,
                response_code,
            )
            self._mark_dead_letter(uid, response_code=response_code, reason=reason)
            self.lastResponseCode = response_code
            self._flash_led("ERROR")
            return

        if failure_kind == "auth_blocked":
            state["attempts"] += 1
            delay = self._compute_backoff(
                state["attempts"],
                self.auth_backoff_base_seconds,
                self.auth_backoff_max_seconds,
            )
            state["next_attempt_at"] = self._clock() + delay
            state["status"] = STATUS_AUTH_BLOCKED
            state["failed_api_key"] = getattr(self.requests, "apiKey", None)
            if entry.get("status") != STATUS_AUTH_BLOCKED:
                entry["status"] = STATUS_AUTH_BLOCKED
                entry["lastResponseCode"] = response_code
                self._persist_cache()

            if response_code != self.lastResponseCode:
                logging.warning(
                    "Upload for scan %s blocked by authentication (HTTP %s); "
                    "backing off %.1fs.",
                    uid,
                    response_code,
                    delay,
                )
            self.lastResponseCode = response_code
            self._flash_led("ERROR")
            return

        # Retryable failure (5xx, 408, 429, network/transport error -1)
        delay = self._schedule_retry(uid, state)
        if response_code != self.lastResponseCode:
            logging.warning(
                "Retryable upload failure for scan %s (HTTP %s); retrying in %.1fs.",
                uid,
                response_code,
                delay,
            )
        self._flash_led("ERROR")

        if response_code == -1:
            self.isConnected = bool(self.requests.sendHeartbeat())
            if not self.isConnected:
                self._defer_for_offline(self._clock())

        self.lastResponseCode = response_code

    def measure(self) -> None:
        self._drain_new_items()
        now = self._clock()
        self._refresh_auth_if_changed(now)

        uid = self._next_due_uid(now)
        if uid is None:
            if self._pending:
                earliest = min(
                    state["next_attempt_at"] for state in self._pending.values()
                )
                wait_seconds = min(self.queue_poll_timeout, max(0.0, earliest - now))
            else:
                wait_seconds = self.queue_poll_timeout

            try:
                if wait_seconds > 0:
                    item = self.dataQueue.get(timeout=wait_seconds)
                else:
                    item = self.dataQueue.get_nowait()
            except Empty:
                item = None

            if item is not None:
                dirty = self._ingest_item(item, self._clock())
                if self._drain_new_items():
                    dirty = False
                if dirty:
                    self._persist_cache()

            now = self._clock()
            self._refresh_auth_if_changed(now)
            uid = self._next_due_uid(now)
            if uid is None:
                return

        self._process_item(uid)
