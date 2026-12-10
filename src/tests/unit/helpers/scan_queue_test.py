"""Unit tests for the SQLite-backed OfflineScanQueue helper."""

from pathlib import Path
import tempfile
import unittest

from helpers.scan_queue import (
    OfflineScanQueue,
    classify_upload_failure,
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

    def make_queue(self, clock=None, **kwargs) -> OfflineScanQueue:
        q = OfflineScanQueue(
            str(self.db_path),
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

    def sample_nested_data(self, text="") -> dict:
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
            "SoundController": {"data": {"TranscribedText": text}},
            "LEDDriver": {"data": {"initialized": 1}, "events": {"CAMERA": [False, None]}},
        }

    def test_enqueue_preserves_incoming_data_and_injects_transcription(self):
        q = self.make_queue()
        incoming = self.sample_nested_data(text="")
        incoming["BME688"]["data"]["iaq_accuracy"] = 3
        q.enqueue("scan-raw", self.sample_files("scan-raw"), incoming)

        rec = q.get("scan-raw")
        self.assertEqual(rec.payload, incoming)
        self.assertTrue(rec.needs_transcription)

        q.save_transcription("scan-raw", "apple peel")
        rec = q.get("scan-raw")
        upload = rec.upload_data()
        self.assertEqual(upload["BME688"]["data"]["iaq_accuracy"], 3)
        self.assertEqual(upload["SoundController"]["data"]["TranscribedText"], "apple peel")

    def test_enqueue_always_transcribes_when_empty_and_respects_existing_transcription(self):
        q = self.make_queue()
        q.enqueue("needs-whisper", self.sample_files("needs-whisper"), self.sample_nested_data(text=""))
        q.enqueue("pre-transcribed", self.sample_files("pre-transcribed"), self.sample_nested_data(text="banana peel"))

        rec_empty = q.get("needs-whisper")
        self.assertIsNone(rec_empty.transcription)
        self.assertTrue(rec_empty.needs_transcription)

        rec_existing = q.get("pre-transcribed")
        self.assertEqual(rec_existing.transcription, "banana peel")
        self.assertFalse(rec_existing.needs_transcription)

    def test_legacy_persisted_rows_with_user_trigger_still_load_cleanly(self):
        q = self.make_queue()
        legacy_payload = self.sample_nested_data(text="")
        legacy_payload["DriverManager"] = {"data": {"userTrigger": False}}

        # Simulate a pre-upgrade row where legacy enqueue stored transcription="" for non-user scans
        # and another pending user scan with transcription=NULL.
        import json

        with q._conn:
            q._conn.execute(
                "INSERT INTO scans (uid, files_json, payload_json, transcription, dead_letter, created_at) "
                "VALUES (?, ?, ?, ?, 0, ?)",
                ("legacy-done", json.dumps(self.sample_files("legacy-done")), json.dumps(legacy_payload), "", 1.0),
            )
            q._conn.execute(
                "INSERT INTO scans (uid, files_json, payload_json, transcription, dead_letter, created_at) "
                "VALUES (?, ?, ?, ?, 0, ?)",
                ("legacy-pending", json.dumps(self.sample_files("legacy-pending")), json.dumps(legacy_payload), None, 2.0),
            )

        self.assertFalse(q.get("legacy-done").needs_transcription)
        self.assertTrue(q.get("legacy-pending").needs_transcription)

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
        q.enqueue("scan-1", files, self.sample_nested_data())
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
        q.schedule_retry("scan-1")
        clock.advance(5.0)
        q.schedule_retry("scan-1")
        q.schedule_auth_retry("scan-1", failed_key="key-1")
        self.assertEqual(q._conn.total_changes, changes_before)

        # ACK deletes from SQLite.
        q.ack("scan-1")
        self.assertIsNone(q.get("scan-1"))
        self.assertEqual(q.pending_uids(), set())

    def test_global_exponential_backoff_jitter_cap_and_rotation(self):
        clock = FakeClock()
        q = self.make_queue(
            clock=clock,
            retry_base_seconds=5.0,
            retry_max_seconds=20.0,
            jitter_fn=lambda _lo, _hi: 1.1,
        )
        q.enqueue("a", self.sample_files("a"), self.sample_nested_data())
        q.enqueue("b", self.sample_files("b"), self.sample_nested_data())

        # Failing item "a" pauses the queue globally and rotates "a" behind "b".
        self.assertAlmostEqual(q.schedule_retry("a"), 5.5)
        self.assertIsNone(q.next_due())
        self.assertAlmostEqual(q.seconds_until_next_due(), 5.5)

        # Once global backoff expires, unrotated "b" runs ahead of failed "a".
        clock.advance(5.5)
        self.assertEqual(q.next_due().uid, "b")
        q.ack("b")

        # Successful ack resets global backoff so "a" is immediately eligible next.
        self.assertEqual(q.next_due().uid, "a")
        self.assertAlmostEqual(q.schedule_retry("a"), 5.5)
        clock.advance(5.5)
        self.assertAlmostEqual(q.schedule_retry("a"), 11.0)
        clock.advance(11.0)
        self.assertAlmostEqual(q.schedule_retry("a"), 22.0)  # capped at 20 * 1.1
        clock.advance(22.0)
        self.assertAlmostEqual(q.schedule_retry("a"), 22.0)

    def test_auth_blocked_wakes_on_new_key_including_from_none(self):
        clock = FakeClock()
        q = self.make_queue(clock=clock, auth_backoff_base_seconds=60.0)
        q.enqueue("s1", self.sample_files("s1"), self.sample_nested_data())
        q.schedule_auth_retry("s1", failed_key=None)
        self.assertTrue(q.has_auth_blocked())
        self.assertIsNone(q.next_due())
        self.assertAlmostEqual(q.seconds_until_next_due(), 60.0)

        # Provisioning a key wakes the queue immediately.
        self.assertTrue(q.unblock_if_key_changed("new-key"))
        self.assertFalse(q.has_auth_blocked())
        self.assertEqual(q.next_due().uid, "s1")

    def test_corrupt_sqlite_db_is_quarantined_and_recreated(self):
        self.db_path.write_bytes(b"not a valid sqlite database")
        q = self.make_queue()
        self.assertTrue(Path(f"{self.db_path}.corrupt").exists())
        q.enqueue("fresh", self.sample_files("fresh"), self.sample_nested_data())
        self.assertEqual(q.pending_uids(), {"fresh"})

    def test_missing_media_files_detection(self):
        files = self.sample_files("check")
        self.assertEqual(missing_media_files(files), [])
        Path(files["depthImage"]).unlink()
        self.assertEqual(missing_media_files(files), ["depthImage"])


if __name__ == "__main__":
    unittest.main()
