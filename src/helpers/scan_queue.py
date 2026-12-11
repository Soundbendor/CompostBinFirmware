"""
SQLite-backed offline scan queue with exponential backoff, failure classification,
and dead-lettering.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import math
import os
import random
import sqlite3
from time import monotonic, time
from typing import Any, Callable, Literal

DEFAULT_DB_PATH = "../data/queue.db"

REQUIRED_FILE_KEYS = (
    "colorImage",
    "depthImage",
    "heatmapImage",
    "topologyMap",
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


FailureKind = Literal["auth_blocked", "terminal", "retryable"]


@dataclass(frozen=True)
class BackoffConfig:
    """Immutable backoff and jitter parameters for ``OfflineScanQueue``."""

    retry_base_seconds: float = DEFAULT_RETRY_BASE_SECONDS
    retry_max_seconds: float = DEFAULT_RETRY_MAX_SECONDS
    auth_base_seconds: float = DEFAULT_AUTH_BACKOFF_BASE_SECONDS
    auth_max_seconds: float = DEFAULT_AUTH_BACKOFF_MAX_SECONDS
    jitter_ratio: float = DEFAULT_JITTER_RATIO

    def __post_init__(self) -> None:
        retry_base = max(0.0, float(self.retry_base_seconds))
        retry_max = max(retry_base, float(self.retry_max_seconds))
        auth_base = max(0.0, float(self.auth_base_seconds))
        auth_max = max(auth_base, float(self.auth_max_seconds))
        jitter = max(0.0, min(1.0, float(self.jitter_ratio)))
        object.__setattr__(self, "retry_base_seconds", retry_base)
        object.__setattr__(self, "retry_max_seconds", retry_max)
        object.__setattr__(self, "auth_base_seconds", auth_base)
        object.__setattr__(self, "auth_max_seconds", auth_max)
        object.__setattr__(self, "jitter_ratio", jitter)


def classify_upload_failure(response_code: int, response_str: str = "") -> FailureKind:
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
        return self.transcription is None

    def upload_data(self) -> dict[str, Any]:
        data = dict(self.payload)
        sound = dict(data.get("SoundController") or {})
        sound_data = dict(sound.get("data") or {})
        sound_data["TranscribedText"] = self.transcription or ""
        sound["data"] = sound_data
        data["SoundController"] = sound
        return data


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
        backoff: BackoffConfig | None = None,
        clock: Callable[[], float] = monotonic,
        jitter_fn: Callable[[float, float], float] = random.uniform,
    ) -> None:
        self.db_path = db_path
        self.backoff = backoff or BackoffConfig()
        self._clock = clock
        self._jitter_fn = jitter_fn

        self._attempts: int = 0
        self._next_attempt_at: float = 0.0
        self._auth_blocked: bool = False
        self._auth_failed_key: str | None = None
        self._item_attempts: dict[str, int] = {}
        self._rotated_order: dict[str, int] = {}
        self._rotation_seq: int = 0
        self._conn: sqlite3.Connection | None = self._open_db()

    @property
    def _db(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("OfflineScanQueue is closed")
        return self._conn

    def _connect_and_init(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(_SCHEMA_SQL)
            return conn
        except Exception:
            conn.close()
            raise

    def _open_db(self) -> sqlite3.Connection:
        db_dir = os.path.dirname(self.db_path) or "."
        os.makedirs(db_dir, exist_ok=True)
        try:
            return self._connect_and_init()
        except sqlite3.DatabaseError:
            logging.exception(
                "SQLite queue at %s is corrupt; quarantining.", self.db_path
            )
            _quarantine_file(self.db_path)
            for suffix in ("-wal", "-shm"):
                _quarantine_file(f"{self.db_path}{suffix}")
            return self._connect_and_init()

    def __enter__(self) -> OfflineScanQueue:
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.close()

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _compute_backoff(self, attempts: int, base: float, maximum: float) -> float:
        if base <= 0.0 or maximum <= 0.0:
            return 0.0
        exp = max(0, attempts - 1)
        try:
            raw = min(maximum, math.ldexp(base, exp))
        except OverflowError:
            raw = maximum
        low = max(0.0, 1.0 - self.backoff.jitter_ratio)
        high = 1.0 + self.backoff.jitter_ratio
        return max(0.0, raw * self._jitter_fn(low, high))

    def enqueue(
        self,
        uid: str,
        file_names: dict[str, str],
        data: dict[str, Any],
        *,
        transcription: str | None = None,
    ) -> None:
        with self._db:
            self._db.execute(
                "INSERT OR IGNORE INTO scans "
                "(uid, files_json, payload_json, transcription, dead_letter, created_at) "
                "VALUES (?, ?, ?, ?, 0, ?)",
                (
                    uid,
                    json.dumps(file_names),
                    json.dumps(data),
                    transcription,
                    time(),
                ),
            )

    def save_transcription(self, uid: str, text: str) -> None:
        with self._db:
            self._db.execute(
                "UPDATE scans SET transcription = ? WHERE uid = ?",
                (text, uid),
            )
        self._item_attempts.pop(uid, None)

    def _reset_backoff(self) -> None:
        self._attempts = 0
        self._next_attempt_at = 0.0
        self._auth_blocked = False
        self._auth_failed_key = None

    def _rotate_to_back(self, uid: str) -> None:
        self._rotation_seq += 1
        self._rotated_order[uid] = self._rotation_seq

    def _clear_item_state(self, uid: str) -> None:
        self._rotated_order.pop(uid, None)
        self._item_attempts.pop(uid, None)

    def _schedule_backoff(
        self,
        uid: str,
        *,
        base: float,
        maximum: float,
        auth_blocked: bool,
        failed_key: str | None = None,
    ) -> float:
        if self._auth_blocked != auth_blocked:
            self._attempts = 0
        self._rotate_to_back(uid)
        self._attempts += 1
        self._auth_blocked = auth_blocked
        self._auth_failed_key = failed_key
        delay = self._compute_backoff(self._attempts, base, maximum)
        self._next_attempt_at = self._clock() + delay
        return delay

    def ack(self, uid: str) -> None:
        with self._db:
            self._db.execute("DELETE FROM scans WHERE uid = ?", (uid,))
        self._clear_item_state(uid)
        self._reset_backoff()

    def mark_dead_letter(self, uid: str) -> None:
        with self._db:
            self._db.execute(
                "UPDATE scans SET dead_letter = 1 WHERE uid = ?", (uid,)
            )
        self._clear_item_state(uid)

    def schedule_retry(
        self,
        uid: str,
        *,
        max_attempts: int | None = None,
    ) -> float | None:
        """
        Rotate ``uid`` to the back of the queue and advance the global backoff
        timer without writing to disk. Returns the delay in seconds, or ``None``
        if ``max_attempts`` was reached and the scan was dead-lettered.
        """
        if max_attempts is not None:
            tries = self._item_attempts.get(uid, 0) + 1
            self._item_attempts[uid] = tries
            if tries >= max_attempts:
                self.mark_dead_letter(uid)
                return None

        return self._schedule_backoff(
            uid,
            base=self.backoff.retry_base_seconds,
            maximum=self.backoff.retry_max_seconds,
            auth_blocked=False,
        )

    def schedule_auth_retry(self, uid: str, failed_key: str | None) -> float:
        """Rotate ``uid`` and apply slower global backoff for 401/403."""
        return self._schedule_backoff(
            uid,
            base=self.backoff.auth_base_seconds,
            maximum=self.backoff.auth_max_seconds,
            auth_blocked=True,
            failed_key=failed_key,
        )

    def has_auth_blocked(self) -> bool:
        return self._auth_blocked

    def unblock_if_key_changed(self, current_key: str | None) -> bool:
        """Reset global auth backoff immediately when credentials have changed."""
        if (
            self._auth_blocked
            and current_key
            and current_key != self._auth_failed_key
        ):
            self._reset_backoff()
            return True
        return False

    def _has_active(self) -> bool:
        return (
            self._db.execute(
                "SELECT 1 FROM scans WHERE dead_letter = 0 LIMIT 1"
            ).fetchone()
            is not None
        )

    def _uids_by_state(self, *, dead_letter: bool) -> set[str]:
        rows = self._db.execute(
            "SELECT uid FROM scans WHERE dead_letter = ?",
            (int(dead_letter),),
        ).fetchall()
        return {row[0] for row in rows}

    def next_due(self) -> ScanRecord | None:
        if self._clock() < self._next_attempt_at:
            return None
        rows = self._db.execute(
            "SELECT uid FROM scans WHERE dead_letter = 0 ORDER BY rowid ASC"
        ).fetchall()
        if not rows:
            return None
        uid = min(
            (row[0] for row in rows),
            key=lambda candidate: self._rotated_order.get(candidate, 0),
        )
        return self.get(uid)

    def seconds_until_next_due(self) -> float | None:
        if not self._has_active():
            return None
        return max(0.0, self._next_attempt_at - self._clock())

    def pending_uids(self) -> set[str]:
        return self._uids_by_state(dead_letter=False)

    def dead_letter_uids(self) -> set[str]:
        return self._uids_by_state(dead_letter=True)

    def get(self, uid: str) -> ScanRecord | None:
        row = self._db.execute(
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
