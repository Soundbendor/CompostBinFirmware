"""Unit tests for the SQLite-backed OfflineScanQueue helper."""

from pathlib import Path
import tempfile
import unittest

from helpers.scan_queue import (
    BackoffConfig,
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

    def test_enqueue_always_marks_scan_needing_transcription(self):
        q = self.make_queue()
        q.enqueue("empty-text", self.sample_files("empty-text"), self.sample_nested_data(text=""))
        q.enqueue("stale-text", self.sample_files("stale-text"), self.sample_nested_data(text="banana peel"))

        for uid in ("empty-text", "stale-text"):
            rec = q.get(uid)
            self.assertIsNone(rec.transcription)
            self.assertTrue(rec.needs_transcription)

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
        q = self.make_queue(
            clock=clock,
            backoff=BackoffConfig(retry_base_seconds=5.0, retry_max_seconds=20.0),
        )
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
            backoff=BackoffConfig(retry_base_seconds=5.0, retry_max_seconds=20.0),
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
        q = self.make_queue(
            clock=clock,
            backoff=BackoffConfig(auth_base_seconds=60.0),
        )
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

    def test_enqueue_can_persist_transcription_in_single_write(self):
        q = self.make_queue()
        before = q._conn.total_changes
        q.enqueue(
            "pre-done",
            self.sample_files("pre-done"),
            self.sample_nested_data(),
            transcription="coffee grounds",
        )
        self.assertEqual(q._conn.total_changes, before + 1)
        rec = q.get("pre-done")
        self.assertEqual(rec.transcription, "coffee grounds")
        self.assertFalse(rec.needs_transcription)

    def test_missing_media_files_detection(self):
        files = self.sample_files("check")
        self.assertEqual(missing_media_files(files), [])
        # Legacy voiceRecording key pointing to a deleted wav is not required.
        files_with_legacy = dict(files, voiceRecording=str(self.data_dir / "deleted.wav"))
        self.assertEqual(missing_media_files(files_with_legacy), [])
        Path(files["depthImage"]).unlink()
        self.assertEqual(missing_media_files(files), ["depthImage"])

    def test_backoff_config_clamps_invalid_values(self):
        cfg = BackoffConfig(
            retry_base_seconds=-5.0,
            retry_max_seconds=-1.0,
            auth_base_seconds=120.0,
            auth_max_seconds=30.0,
            jitter_ratio=2.5,
        )
        self.assertEqual(cfg.retry_base_seconds, 0.0)
        self.assertEqual(cfg.retry_max_seconds, 0.0)
        self.assertEqual(cfg.auth_base_seconds, 120.0)
        self.assertEqual(cfg.auth_max_seconds, 120.0)
        self.assertEqual(cfg.jitter_ratio, 1.0)

        zero_jitter = BackoffConfig(jitter_ratio=-0.5)
        self.assertEqual(zero_jitter.jitter_ratio, 0.0)

    def test_long_outage_backoff_never_overflows(self):
        clock = FakeClock()
        q = self.make_queue(
            clock=clock,
            backoff=BackoffConfig(retry_base_seconds=5.0, retry_max_seconds=300.0),
            jitter_fn=lambda _lo, _hi: 1.0,
        )
        q.enqueue("s1", self.sample_files("s1"), self.sample_nested_data())
        q._attempts = 1100
        delay = q.schedule_retry("s1")
        self.assertEqual(delay, 300.0)

    def test_backoff_resets_attempt_count_when_switching_modes(self):
        clock = FakeClock()
        q = self.make_queue(
            clock=clock,
            backoff=BackoffConfig(
                retry_base_seconds=5.0,
                retry_max_seconds=300.0,
                auth_base_seconds=60.0,
                auth_max_seconds=900.0,
            ),
            jitter_fn=lambda _lo, _hi: 1.0,
        )
        q.enqueue("s1", self.sample_files("s1"), self.sample_nested_data())

        # Several retryable failures build up _attempts.
        for _ in range(5):
            q.schedule_retry("s1")

        # Switching to auth-blocked starts fresh at auth_base_seconds (60s), not 900s.
        self.assertEqual(q.schedule_auth_retry("s1", failed_key="k1"), 60.0)
        self.assertEqual(q.schedule_auth_retry("s1", failed_key="k1"), 120.0)

        # Switching back to retryable starts fresh at retry_base_seconds (5s).
        self.assertEqual(q.schedule_retry("s1"), 5.0)
        self.assertFalse(q.has_auth_blocked())

    def test_fifo_order_survives_monotonic_clock_reset_on_reboot(self):
        clock_before_reboot = FakeClock(initial=100_000.0)
        q1 = OfflineScanQueue(str(self.db_path), clock=clock_before_reboot)
        q1.enqueue("first", self.sample_files("first"), self.sample_nested_data())
        created_at = q1._conn.execute(
            "SELECT created_at FROM scans WHERE uid = ?", ("first",)
        ).fetchone()[0]
        # Persisted created_at uses wall-clock epoch, not monotonic uptime.
        self.assertGreater(created_at, 1_000_000_000.0)
        q1.close()

        # Simulate a device reboot where monotonic() resets near 0.
        clock_after_reboot = FakeClock(initial=10.0)
        q2 = self.make_queue(clock=clock_after_reboot)
        q2.enqueue("second", self.sample_files("second"), self.sample_nested_data())

        self.assertEqual(q2.next_due().uid, "first")
        q2.ack("first")
        self.assertEqual(q2.next_due().uid, "second")

    def test_schedule_retry_max_attempts_dead_letters_and_clears_on_save(self):
        clock = FakeClock()
        q = self.make_queue(
            clock=clock,
            backoff=BackoffConfig(retry_base_seconds=5.0),
            jitter_fn=lambda _lo, _hi: 1.0,
        )
        q.enqueue("s1", self.sample_files("s1"), self.sample_nested_data())

        self.assertEqual(q.schedule_retry("s1", max_attempts=3), 5.0)
        self.assertEqual(q.schedule_retry("s1", max_attempts=3), 10.0)
        # Saving transcription clears the per-item attempt counter (while leaving
        # global backoff intact), so a new max_attempts=2 cap starts from 0.
        q.save_transcription("s1", "carrot")
        self.assertEqual(q.schedule_retry("s1", max_attempts=2), 20.0)
        self.assertIsNone(q.schedule_retry("s1", max_attempts=2))
        self.assertEqual(q.pending_uids(), set())
        self.assertEqual(q.dead_letter_uids(), {"s1"})

    def test_enqueue_is_idempotent_on_duplicate_uid(self):
        q = self.make_queue()
        q.enqueue("dup", self.sample_files("dup"), self.sample_nested_data(text=""))
        q.save_transcription("dup", "apple")
        # Re-enqueuing same uid must not overwrite cached transcription.
        q.enqueue("dup", self.sample_files("dup"), self.sample_nested_data(text=""))
        rec = q.get("dup")
        self.assertEqual(rec.transcription, "apple")

    def test_context_manager_closes_queue_and_rejects_use_after_close(self):
        with OfflineScanQueue(str(self.db_path), clock=FakeClock()) as q:
            q.enqueue("s1", self.sample_files("s1"), self.sample_nested_data())
            self.assertEqual(q.pending_uids(), {"s1"})

        with self.assertRaises(RuntimeError):
            q.pending_uids()

    def test_unblock_if_key_changed_ignores_unchanged_empty_or_unblocked(self):
        q = self.make_queue()
        q.enqueue("s1", self.sample_files("s1"), self.sample_nested_data())
        self.assertFalse(q.unblock_if_key_changed("any-key"))

        q.schedule_auth_retry("s1", failed_key="key-1")
        self.assertFalse(q.unblock_if_key_changed(None))
        self.assertFalse(q.unblock_if_key_changed(""))
        self.assertFalse(q.unblock_if_key_changed("key-1"))
        self.assertTrue(q.has_auth_blocked())

    def test_corrupt_db_with_sidecars_recovers_cleanly(self):
        self.db_path.write_bytes(b"corrupt main db")
        Path(f"{self.db_path}-wal").write_bytes(b"corrupt wal")
        Path(f"{self.db_path}-shm").write_bytes(b"corrupt shm")

        with self.assertLogs(level="ERROR"):
            q = self.make_queue()

        self.assertTrue(Path(f"{self.db_path}.corrupt").exists())
        self.assertEqual(
            Path(f"{self.db_path}.corrupt").read_bytes(), b"corrupt main db"
        )
        # Corrupt sidecars must not remain in place (either removed by SQLite
        # when closing the failed connection or moved to .corrupt).
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{self.db_path}{suffix}")
            if sidecar.exists():
                self.assertNotIn(b"corrupt", sidecar.read_bytes())
        q.enqueue("fresh", self.sample_files("fresh"), self.sample_nested_data())
        self.assertEqual(q.pending_uids(), {"fresh"})


if __name__ == "__main__":
    unittest.main()
