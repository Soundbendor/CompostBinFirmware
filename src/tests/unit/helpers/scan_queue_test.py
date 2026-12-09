"""Unit tests for the SQLite-backed OfflineScanQueue helper."""

import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from helpers.scan_queue import (
    OfflineScanQueue,
    classify_upload_failure,
    extract_scan_payload,
    missing_media_files,
)


class FakeClock:
    def __init__(self, initial: float = 1000.0):
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class OfflineScanQueueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        self.db_path = self.data_dir / "queue.db"
        self.legacy_path = self.data_dir / "cachedData.dat"

    def make_queue(self, clock=None, **kwargs) -> OfflineScanQueue:
        q = OfflineScanQueue(
            str(self.db_path),
            legacy_cache_path=str(self.legacy_path),
            clock=clock or FakeClock(),
            jitter_fn=kwargs.pop("jitter_fn", lambda _lo, _hi: 1.0),
            **kwargs,
        )
        self.addCleanup(q.close)
        return q

    def sample_files(self, uid="scan-1") -> dict[str, str]:
        files = {}
        for key in (
            "colorImage",
            "depthImage",
            "heatmapImage",
            "topologyMap",
            "voiceRecording",
        ):
            p = self.data_dir / f"{uid}-{key}"
            p.write_bytes(b"synthetic")
            files[key] = str(p)
        return files

    def sample_nested_data(self, user_trigger=True, text="") -> dict:
        return {
            "NAU7802": {"data": {"weight": 100.5, "weight_delta": 12.25}},
            "BME688": {
                "data": {
                    "temperature(c)": 22.0,
                    "pressure(kpa)": 101.2,
                    "humidity(%rh)": 55.0,
                    "iaq": 40.0,
                    "CO2-eq": 600.0,
                    "bVOC-eq": 0.5,
                }
            },
            "DriverManager": {"data": {"userTrigger": user_trigger}},
            "SoundController": {"data": {"TranscribedText": text}},
            "LEDDriver": {"data": {"initialized": 1}, "events": {"CAMERA": [False, None]}},
        }

    def test_extract_scan_payload_strips_superfluous_driver_fields(self):
        flat = extract_scan_payload(self.sample_nested_data(user_trigger=True, text="peel"))
        self.assertEqual(
            flat,
            {
                "userTrigger": True,
                "total_weight": 100.5,
                "weight_delta": 12.25,
                "temperature": 22.0,
                "pressure": 101.2,
                "humidity": 55.0,
                "iaq": 40.0,
                "co2_eq": 600.0,
                "tvoc": 0.5,
                "transcription": "peel",
            },
        )
        # Flat dict passes through unchanged.
        self.assertEqual(extract_scan_payload(flat), flat)

    def test_classify_upload_failure_buckets(self):
        for code in (401, 403):
            self.assertEqual(classify_upload_failure(code), "auth_blocked")
        self.assertEqual(
            classify_upload_failure(-1, "Missing FastAPI key"), "auth_blocked"
        )
        for code in (400, 404, 413, 415, 422):
            self.assertEqual(classify_upload_failure(code), "terminal")
        for code in (-1, 408, 429, 500, 502, 503, 504, 200):
            self.assertEqual(classify_upload_failure(code), "retryable")

    def test_sqlite_uses_wal_mode_and_persists_only_on_transitions(self):
        clock = FakeClock()
        q = self.make_queue(clock=clock, retry_base_seconds=5.0, retry_max_seconds=20.0)
        mode = q._conn.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(mode.lower(), "wal")

        files = self.sample_files("scan-1")
        q.enqueue("scan-1", files, self.sample_nested_data(user_trigger=True))
        rec = q.next_due()
        self.assertIsNotNone(rec)
        self.assertTrue(rec.needs_transcription)

        # Save silent transcription -> no longer needs Whisper.
        q.save_transcription("scan-1", "")
        rec = q.get("scan-1")
        self.assertEqual(rec.transcription, "")
        self.assertFalse(rec.needs_transcription)

        # Transient retries must NOT touch SQLite (total_changes stays constant).
        changes_before = q._conn.total_changes
        q.schedule_retry("scan-1", network_down=True)
        clock.advance(5.0)
        q.schedule_retry("scan-1", network_down=True)
        q.schedule_auth_retry("scan-1", failed_key="key-1")
        self.assertEqual(q._conn.total_changes, changes_before)

        # ACK deletes from SQLite.
        q.ack("scan-1")
        self.assertIsNone(q.get("scan-1"))
        self.assertEqual(q.pending_uids(), set())

    def test_exponential_backoff_jitter_cap_and_per_item_isolation(self):
        clock = FakeClock()
        q = self.make_queue(
            clock=clock,
            retry_base_seconds=5.0,
            retry_max_seconds=20.0,
            jitter_fn=lambda _lo, _hi: 1.1,
        )
        q.enqueue("a", self.sample_files("a"), self.sample_nested_data(user_trigger=False))
        q.enqueue("b", self.sample_files("b"), self.sample_nested_data(user_trigger=False))

        self.assertAlmostEqual(q.schedule_retry("a"), 5.5)
        # Item b is still immediately due while item a backs off.
        self.assertEqual(q.next_due().uid, "b")
        q.ack("b")
        self.assertIsNone(q.next_due())
        self.assertAlmostEqual(q.seconds_until_next_due(), 5.5)

        clock.advance(5.5)
        self.assertEqual(q.next_due().uid, "a")
        self.assertAlmostEqual(q.schedule_retry("a"), 11.0)
        clock.advance(11.0)
        self.assertAlmostEqual(q.schedule_retry("a"), 22.0)  # capped at 20 * 1.1
        clock.advance(22.0)
        self.assertAlmostEqual(q.schedule_retry("a"), 22.0)

    def test_network_down_defers_all_non_auth_items_together(self):
        clock = FakeClock()
        q = self.make_queue(clock=clock, retry_base_seconds=5.0, retry_max_seconds=40.0)
        q.enqueue("s1", self.sample_files("s1"), self.sample_nested_data(user_trigger=False))
        q.enqueue("s2", self.sample_files("s2"), self.sample_nested_data(user_trigger=False))

        q.schedule_retry("s1", network_down=True)
        # Neither s1 nor s2 should hammer the dead network before the 5s window elapses.
        self.assertIsNone(q.next_due())
        self.assertAlmostEqual(q.seconds_until_next_due(), 5.0)

        clock.advance(5.0)
        self.assertIsNotNone(q.next_due())

    def test_auth_blocked_wakes_on_new_key_including_from_none(self):
        clock = FakeClock()
        q = self.make_queue(clock=clock, auth_backoff_base_seconds=60.0)
        q.enqueue("s1", self.sample_files("s1"), self.sample_nested_data(user_trigger=False))
        q.schedule_auth_retry("s1", failed_key=None)
        self.assertTrue(q.has_auth_blocked())
        self.assertIsNone(q.next_due())
        self.assertAlmostEqual(q.seconds_until_next_due(), 60.0)

        # Provisioning a key wakes the scan immediately.
        self.assertEqual(q.unblock_if_key_changed("new-key"), 1)
        self.assertFalse(q.has_auth_blocked())
        self.assertEqual(q.next_due().uid, "s1")

    def test_migrates_legacy_cached_data_and_preserves_state(self):
        files_pending = self.sample_files("legacy-pending")
        files_silent = self.sample_files("legacy-silent")
        files_dead = self.sample_files("legacy-dead")
        legacy_payload = {
            "legacy-pending": {
                "fileNames": files_pending,
                "data": self.sample_nested_data(user_trigger=True, text=""),
            },
            "legacy-silent": {
                "fileNames": files_silent,
                "data": self.sample_nested_data(user_trigger=True, text=""),
                "transcribed": True,
            },
            "legacy-dead": {
                "fileNames": files_dead,
                "data": self.sample_nested_data(user_trigger=False),
                "status": "dead_letter",
            },
        }
        self.legacy_path.write_text(json.dumps(legacy_payload), encoding="utf-8")

        q = self.make_queue()
        self.assertFalse(self.legacy_path.exists())
        self.assertEqual(q.pending_uids(), {"legacy-pending", "legacy-silent"})
        self.assertEqual(q.dead_letter_uids(), {"legacy-dead"})
        self.assertTrue(q.get("legacy-pending").needs_transcription)
        self.assertFalse(q.get("legacy-silent").needs_transcription)
        self.assertEqual(q.get("legacy-silent").transcription, "")

    def test_corrupt_legacy_cache_is_quarantined_not_wiped(self):
        self.legacy_path.write_text("{corrupt json", encoding="utf-8")
        q = self.make_queue()
        self.assertEqual(q.pending_uids(), set())
        self.assertFalse(self.legacy_path.exists())
        quarantined = Path(f"{self.legacy_path}.corrupt")
        self.assertTrue(quarantined.exists())
        self.assertEqual(quarantined.read_text(encoding="utf-8"), "{corrupt json")

    def test_corrupt_sqlite_db_is_quarantined_and_recreated(self):
        self.db_path.write_bytes(b"not a valid sqlite database")
        q = self.make_queue()
        self.assertTrue(Path(f"{self.db_path}.corrupt").exists())
        q.enqueue("fresh", self.sample_files("fresh"), self.sample_nested_data(user_trigger=False))
        self.assertEqual(q.pending_uids(), {"fresh"})

    def test_missing_media_files_detection(self):
        files = self.sample_files("check")
        self.assertEqual(missing_media_files(files), [])
        Path(files["depthImage"]).unlink()
        self.assertEqual(missing_media_files(files), ["depthImage"])


if __name__ == "__main__":
    unittest.main()
