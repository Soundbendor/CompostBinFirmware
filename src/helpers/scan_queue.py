"""
SQLite-backed offline scan queue with exponential backoff, failure classification,
dead-lettering, and one-time migration from legacy ``cachedData.dat`` files.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import os
import random
import sqlite3
from time import monotonic
from typing import Any, Callable

DEFAULT_DB_PATH = "../data/queue.db"
LEGACY_CACHE_PATH = "../data/cachedData.dat"

REQUIRED_FILE_KEYS = (
    "colorImage",
    "depthImage",
    "heatmapImage",
    "topologyMap",
    "voiceRecording",
)

DEFAULT_RETRY_BASE_SECONDS = 5.0
DEFAULT_RETRY_MAX_SECONDS = 300.0
DEFAULT_AUTH_BACKOFF_BASE_SECONDS = 60.0
DEFAULT_AUTH_BACKOFF_MAX_SECONDS = 900.0
DEFAULT_JITTER_RATIO = 0.2

AUTH_ERROR_STATUS_CODES = frozenset({401, 403})
RETRYABLE_CLIENT_STATUS_CODES = frozenset({408, 429})

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS scans (
    uid TEXT PRIMARY KEY,
    files_json TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    transcription TEXT,
    dead_letter INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
"""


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


def extract_scan_payload(data: dict[str, Any]) -> dict[str, Any]:
    """
    Project a nested ``DriverManager.getJSON()`` snapshot down to the flat
    scalar fields required by ``POST /api/scan`` (passes flat dicts through).
    """
    if (
        "DriverManager" not in data
        and "NAU7802" not in data
        and "BME688" not in data
        and "SoundController" not in data
    ):
        return dict(data)

    nau = data.get("NAU7802", {}).get("data", {})
    bme = data.get("BME688", {}).get("data", {})
    dm = data.get("DriverManager", {}).get("data", {})
    sound = data.get("SoundController", {}).get("data", {})

    payload: dict[str, Any] = {
        "userTrigger": bool(dm.get("userTrigger", False)),
    }
    if "weight" in nau:
        payload["total_weight"] = float(nau["weight"])
    if "weight_delta" in nau:
        payload["weight_delta"] = float(nau["weight_delta"])
    if "temperature(c)" in bme:
        payload["temperature"] = float(bme["temperature(c)"])
    if "pressure(kpa)" in bme:
        payload["pressure"] = float(bme["pressure(kpa)"])
    if "humidity(%rh)" in bme:
        payload["humidity"] = float(bme["humidity(%rh)"])
    if "iaq" in bme:
        payload["iaq"] = float(bme["iaq"])
    if "CO2-eq" in bme:
        payload["co2_eq"] = float(bme["CO2-eq"])
    if "bVOC-eq" in bme:
        payload["tvoc"] = float(bme["bVOC-eq"])

    text = sound.get("TranscribedText")
    if isinstance(text, str) and text:
        payload["transcription"] = text
    return payload


def missing_media_files(file_names: dict[str, Any]) -> list[str]:
    """Return any required media keys that are absent or missing on disk."""
    missing = []
    for key in REQUIRED_FILE_KEYS:
        path = file_names.get(key)
        if not isinstance(path, str) or not path or not os.path.isfile(path):
            missing.append(key)
    return missing


@dataclass
class ScanRecord:
    uid: str
    files: dict[str, str]
    payload: dict[str, Any]
    transcription: str | None
    dead_letter: bool = False

    @property
    def needs_transcription(self) -> bool:
        return self.transcription is None and bool(self.payload.get("userTrigger"))

    def upload_data(self) -> dict[str, Any]:
        return {**self.payload, "transcription": self.transcription or ""}


@dataclass
class _RetryState:
    attempts: int = 0
    next_attempt_at: float = 0.0
    auth_blocked: bool = False
    auth_failed_key: str | None = None


def _quarantine_file(path: str) -> None:
    """Move a corrupt file aside instead of silently wiping it."""
    if not os.path.exists(path):
        return
    target = f"{path}.corrupt"
    try:
        os.replace(path, target)
        logging.error("Quarantined corrupt file %s -> %s", path, target)
    except OSError as exc:
        logging.error("Unable to quarantine corrupt file %s: %s", path, exc)


class OfflineScanQueue:
    """
    Durable SQLite (WAL) offline queue for scans awaiting upload.

    Disk writes happen only on durable state transitions:
      - ``enqueue`` (new scan persisted)
      - ``save_transcription`` (Whisper result cached once)
      - ``ack`` (acknowledged scan removed before deleting local media)
      - ``mark_dead_letter`` (terminal failure persisted; media preserved)

    Backoff timers and auth-blocked state remain in memory so offline outages
    and transient retries cause zero disk writes.
    """

    def __init__(
        self,
        db_path: str = DEFAULT_DB_PATH,
        *,
        legacy_cache_path: str | None = LEGACY_CACHE_PATH,
        retry_base_seconds: float = DEFAULT_RETRY_BASE_SECONDS,
        retry_max_seconds: float = DEFAULT_RETRY_MAX_SECONDS,
        auth_backoff_base_seconds: float = DEFAULT_AUTH_BACKOFF_BASE_SECONDS,
        auth_backoff_max_seconds: float = DEFAULT_AUTH_BACKOFF_MAX_SECONDS,
        jitter_ratio: float = DEFAULT_JITTER_RATIO,
        clock: Callable[[], float] = monotonic,
        jitter_fn: Callable[[float, float], float] = random.uniform,
    ) -> None:
        self.db_path = db_path
        self.legacy_cache_path = legacy_cache_path
        self.retry_base_seconds = max(0.0, float(retry_base_seconds))
        self.retry_max_seconds = max(self.retry_base_seconds, float(retry_max_seconds))
        self.auth_backoff_base_seconds = max(0.0, float(auth_backoff_base_seconds))
        self.auth_backoff_max_seconds = max(
            self.auth_backoff_base_seconds, float(auth_backoff_max_seconds)
        )
        self.jitter_ratio = max(0.0, min(1.0, float(jitter_ratio)))
        self._clock = clock
        self._jitter_fn = jitter_fn

        self._backoff: dict[str, _RetryState] = {}
        self._network_backoff_until: float = 0.0
        self._network_failures: int = 0
        self._conn = self._open_db()

        if self.legacy_cache_path:
            self._migrate_legacy_cache(self.legacy_cache_path)

    def _open_db(self) -> sqlite3.Connection:
        db_dir = os.path.dirname(self.db_path) or "."
        os.makedirs(db_dir, exist_ok=True)
        try:
            conn = sqlite3.connect(self.db_path)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(_SCHEMA_SQL)
            conn.commit()
            return conn
        except sqlite3.DatabaseError:
            logging.exception("SQLite queue at %s is corrupt; quarantining.", self.db_path)
            _quarantine_file(self.db_path)
            for suffix in ("-wal", "-shm"):
                _quarantine_file(f"{self.db_path}{suffix}")
            conn = sqlite3.connect(self.db_path)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(_SCHEMA_SQL)
            conn.commit()
            return conn

    def _migrate_legacy_cache(self, path: str) -> None:
        if not os.path.exists(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as handle:
                loaded = json.load(handle)
        except (OSError, ValueError):
            _quarantine_file(path)
            return

        if not isinstance(loaded, dict):
            _quarantine_file(path)
            return

        now = self._clock()
        with self._conn:
            for idx, (uid, entry) in enumerate(loaded.items()):
                if (
                    not isinstance(entry, dict)
                    or not isinstance(entry.get("fileNames"), dict)
                    or not isinstance(entry.get("data"), dict)
                ):
                    logging.error(
                        "Migrating malformed legacy scan %s as dead-letter.", uid
                    )
                    self._conn.execute(
                        "INSERT OR IGNORE INTO scans "
                        "(uid, files_json, payload_json, transcription, dead_letter, created_at) "
                        "VALUES (?, ?, ?, ?, 1, ?)",
                        (uid, "{}", "{}", "", now + idx * 1e-6),
                    )
                    continue

                payload = extract_scan_payload(entry["data"])
                existing_text = payload.pop("transcription", None)
                if not payload.get("userTrigger"):
                    transcription: str | None = ""
                elif entry.get("transcribed") is True:
                    transcription = existing_text if isinstance(existing_text, str) else ""
                elif isinstance(existing_text, str) and existing_text:
                    transcription = existing_text
                else:
                    transcription = None

                is_dead = 1 if entry.get("status") == "dead_letter" else 0
                self._conn.execute(
                    "INSERT OR IGNORE INTO scans "
                    "(uid, files_json, payload_json, transcription, dead_letter, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        uid,
                        json.dumps(entry["fileNames"]),
                        json.dumps(payload),
                        transcription,
                        is_dead,
                        now + idx * 1e-6,
                    ),
                )

        try:
            os.remove(path)
        except OSError as exc:
            logging.warning("Unable to remove migrated legacy cache %s: %s", path, exc)

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None  # type: ignore[assignment]

    def _compute_backoff(self, attempts: int, base: float, maximum: float) -> float:
        raw = min(maximum, base * (2 ** max(0, attempts - 1)))
        low = max(0.0, 1.0 - self.jitter_ratio)
        high = 1.0 + self.jitter_ratio
        return max(0.0, raw * self._jitter_fn(low, high))

    def enqueue(
        self, uid: str, file_names: dict[str, str], data: dict[str, Any]
    ) -> None:
        payload = extract_scan_payload(data)
        existing_text = payload.pop("transcription", None)
        if not payload.get("userTrigger"):
            transcription: str | None = ""
        elif isinstance(existing_text, str) and existing_text:
            transcription = existing_text
        else:
            transcription = None

        with self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO scans "
                "(uid, files_json, payload_json, transcription, dead_letter, created_at) "
                "VALUES (?, ?, ?, ?, 0, ?)",
                (
                    uid,
                    json.dumps(file_names),
                    json.dumps(payload),
                    transcription,
                    self._clock(),
                ),
            )

    def save_transcription(self, uid: str, text: str) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE scans SET transcription = ? WHERE uid = ?",
                (text, uid),
            )

    def ack(self, uid: str) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM scans WHERE uid = ?", (uid,))
        self._backoff.pop(uid, None)
        self._network_failures = 0
        self._network_backoff_until = 0.0

    def mark_dead_letter(self, uid: str) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE scans SET dead_letter = 1 WHERE uid = ?", (uid,)
            )
        self._backoff.pop(uid, None)

    def schedule_retry(
        self,
        uid: str,
        *,
        network_down: bool = False,
        max_attempts: int | None = None,
    ) -> float | None:
        """
        Schedule exponential backoff for ``uid`` without writing to disk.
        Returns the delay in seconds, or ``None`` if ``max_attempts`` was reached
        and the scan was moved to dead-letter.
        """
        state = self._backoff.setdefault(uid, _RetryState())
        state.attempts += 1
        state.auth_blocked = False
        state.auth_failed_key = None

        if max_attempts is not None and state.attempts >= max_attempts:
            self.mark_dead_letter(uid)
            return None

        now = self._clock()
        delay = self._compute_backoff(
            state.attempts, self.retry_base_seconds, self.retry_max_seconds
        )
        state.next_attempt_at = now + delay

        if network_down:
            self._network_failures += 1
            net_delay = self._compute_backoff(
                self._network_failures,
                self.retry_base_seconds,
                self.retry_max_seconds,
            )
            self._network_backoff_until = max(
                self._network_backoff_until, now + net_delay
            )
            state.next_attempt_at = max(
                state.next_attempt_at, self._network_backoff_until
            )
            return state.next_attempt_at - now

        self._network_failures = 0
        self._network_backoff_until = 0.0
        return delay

    def schedule_auth_retry(self, uid: str, failed_key: str | None) -> float:
        """Schedule slower backoff for 401/403 without writing to disk."""
        state = self._backoff.setdefault(uid, _RetryState())
        state.attempts += 1
        state.auth_blocked = True
        state.auth_failed_key = failed_key
        delay = self._compute_backoff(
            state.attempts,
            self.auth_backoff_base_seconds,
            self.auth_backoff_max_seconds,
        )
        state.next_attempt_at = self._clock() + delay
        return delay

    def has_auth_blocked(self) -> bool:
        return any(state.auth_blocked for state in self._backoff.values())

    def unblock_if_key_changed(self, current_key: str | None) -> int:
        """Wake any auth-blocked scans when credentials have been updated."""
        if not current_key:
            return 0
        unblocked = 0
        for uid in list(self._backoff):
            state = self._backoff[uid]
            if state.auth_blocked and current_key != state.auth_failed_key:
                del self._backoff[uid]
                unblocked += 1
        return unblocked

    def _effective_due_at(self, uid: str) -> float:
        state = self._backoff.get(uid)
        due = state.next_attempt_at if state is not None else 0.0
        if state is None or not state.auth_blocked:
            due = max(due, self._network_backoff_until)
        return due

    def _active_rows(self) -> list[tuple[str, str, str, str | None]]:
        return self._conn.execute(
            "SELECT uid, files_json, payload_json, transcription "
            "FROM scans WHERE dead_letter = 0 ORDER BY created_at ASC"
        ).fetchall()

    def next_due(self) -> ScanRecord | None:
        now = self._clock()
        best: tuple[float, tuple[str, str, str, str | None]] | None = None
        for row in self._active_rows():
            due_at = self._effective_due_at(row[0])
            if due_at <= now and (best is None or due_at < best[0]):
                best = (due_at, row)

        if best is None:
            return None

        uid, files_json, payload_json, transcription = best[1]
        return ScanRecord(
            uid=uid,
            files=json.loads(files_json),
            payload=json.loads(payload_json),
            transcription=transcription,
            dead_letter=False,
        )

    def seconds_until_next_due(self) -> float | None:
        rows = self._active_rows()
        if not rows:
            return None
        now = self._clock()
        earliest = min(self._effective_due_at(row[0]) for row in rows)
        return max(0.0, earliest - now)

    def pending_uids(self) -> set[str]:
        return {row[0] for row in self._active_rows()}

    def dead_letter_uids(self) -> set[str]:
        rows = self._conn.execute(
            "SELECT uid FROM scans WHERE dead_letter = 1"
        ).fetchall()
        return {row[0] for row in rows}

    def get(self, uid: str) -> ScanRecord | None:
        row = self._conn.execute(
            "SELECT uid, files_json, payload_json, transcription, dead_letter "
            "FROM scans WHERE uid = ?",
            (uid,),
        ).fetchone()
        if row is None:
            return None
        return ScanRecord(
            uid=row[0],
            files=json.loads(row[1]),
            payload=json.loads(row[2]),
            transcription=row[3],
            dead_letter=bool(row[4]),
        )
