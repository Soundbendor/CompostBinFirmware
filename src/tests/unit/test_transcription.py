"""Transcription lifecycle, offline queue persistence, and upload retries without hardware."""

import json
import multiprocessing
import os
from pathlib import Path
from queue import Empty, Queue
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from drivers.DeviceKeyManager import DeviceKeyManager
from drivers.sensors.AsyncPublisher import (
    AsyncPublisher,
    STATUS_AUTH_BLOCKED,
    STATUS_DEAD_LETTER,
    classify_upload_failure,
)
from drivers.sensors.AudioTranscriber import AudioTranscriber
from drivers.ThreadedDriver import ThreadedDriver
from helpers import RequestHandler


class FakeClock:
    def __init__(self, initial: float = 1000.0):
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class FakeRequests:
    def __init__(self):
        self.uploads = []
        self.responses = [(True, 200, "ok")]
        self.heartbeat_results = None
        self.heartbeat_calls = 0
        self.apiKey = "fixture-key-1"
        self.next_api_key = None

    def sendAPIRequest(self, files, data):
        self.uploads.append((files, data))
        if len(self.responses) > 1:
            return self.responses.pop(0)
        return self.responses[0]

    def sendHeartbeat(self):
        self.heartbeat_calls += 1
        if self.heartbeat_results is not None:
            if len(self.heartbeat_results) > 1:
                return self.heartbeat_results.pop(0)
            return self.heartbeat_results[0]
        return True

    def updateAPICreds(self):
        if self.next_api_key is not None:
            self.apiKey = self.next_api_key


class RecordingQueue:
    """Queue wrapper that records blocking get(timeout=...) arguments."""

    def __init__(self):
        self._queue = Queue()
        self.get_timeouts = []

    def put(self, item):
        self._queue.put(item)

    def get_nowait(self):
        return self._queue.get_nowait()

    def get(self, block=True, timeout=None):
        self.get_timeouts.append(timeout)
        try:
            return self._queue.get_nowait()
        except Empty:
            raise Empty()

    def empty(self):
        return self._queue.empty()

    def qsize(self):
        return self._queue.qsize()


class UnpicklableModel:
    def __init__(self, *args, **kwargs):
        self.pid = os.getpid()

    def __getstate__(self):
        raise TypeError("A native model must not cross a process boundary")


def create_fake_model_files(directory):
    for filename in ("model.bin", "config.json", "tokenizer.json"):
        (Path(directory) / filename).write_bytes(b"synthetic model fixture")


def initialize_in_child(publisher, model_dir, result):
    with patch.dict(os.environ, {"WHISPER_MODEL_PATH": model_dir}):
        with patch.dict(
            "sys.modules",
            {"faster_whisper": SimpleNamespace(WhisperModel=UnpicklableModel)},
        ):
            publisher.initialize()
    result.put((os.getpid(), publisher.transcriber.model.pid))


class AudioTranscriberTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        create_fake_model_files(self.temp.name)
        self.factory = Mock()
        patcher = patch.dict(
            "sys.modules",
            {"faster_whisper": SimpleNamespace(WhisperModel=self.factory)},
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_loads_only_a_local_cpu_model(self):
        with patch.dict(os.environ, {"WHISPER_CPU_THREADS": "1"}):
            AudioTranscriber(self.temp.name)
        self.factory.assert_called_once_with(
            self.temp.name,
            device="cpu",
            compute_type="int8",
            cpu_threads=1,
            local_files_only=True,
        )

    def test_missing_model_never_falls_back_to_a_download(self):
        with self.assertRaises(FileNotFoundError):
            AudioTranscriber(str(Path(self.temp.name) / "missing"))
        self.factory.assert_not_called()

    def test_missing_tokenizer_never_falls_back_to_a_download(self):
        (Path(self.temp.name) / "tokenizer.json").unlink()
        with self.assertRaises(FileNotFoundError):
            AudioTranscriber(self.temp.name)
        self.factory.assert_not_called()

    def test_consumes_segments_and_preserves_the_string_contract(self):
        model = self.factory.return_value
        model.transcribe.return_value = (
            iter([SimpleNamespace(text=" apple"), SimpleNamespace(text=" peel ")]),
            None,
        )
        transcriber = AudioTranscriber(self.temp.name)
        self.assertEqual(transcriber.transcribe("synthetic.wav"), "apple peel")
        model.transcribe.assert_called_once_with(
            "synthetic.wav", language="en", beam_size=5
        )

    def test_silence_returns_an_empty_string(self):
        self.factory.return_value.transcribe.return_value = (iter([]), None)
        self.assertEqual(AudioTranscriber(self.temp.name).transcribe("silence.wav"), "")


class PublisherTranscriptionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        create_fake_model_files(root)
        self.data_dir = root / "data"
        self.data_dir.mkdir()
        (root / "src").mkdir()
        self.previous_dir = Path.cwd()
        os.chdir(root / "src")
        self.addCleanup(os.chdir, self.previous_dir)
        self.cache = self.data_dir / "cachedData.dat"
        self.requests = FakeRequests()
        request_patcher = patch(
            "drivers.sensors.AsyncPublisher.RequestHandler",
            return_value=self.requests,
        )
        request_patcher.start()
        self.addCleanup(request_patcher.stop)
        sleep_patcher = patch("drivers.sensors.AsyncPublisher.sleep")
        sleep_patcher.start()
        self.addCleanup(sleep_patcher.stop)

    def publisher(self, queue=None, **kwargs):
        publisher = AsyncPublisher(queue if queue is not None else Queue(), **kwargs)
        publisher.data = {"AsyncPublisher": {"data": publisher.createDataDict()}}
        return publisher

    def enqueue(self, publisher, uid="synthetic-scan", user_trigger=True):
        files = {}
        for field in [
            "voiceRecording",
            "colorImage",
            "depthImage",
            "heatmapImage",
            "topologyMap",
        ]:
            path = self.data_dir / f"{uid}-{field}"
            path.write_bytes(b"synthetic fixture")
            files[field] = str(path)
        data = {
            "DriverManager": {"data": {"userTrigger": user_trigger}},
            "SoundController": {"data": {"TranscribedText": ""}},
        }
        publisher.dataQueue.put((uid, files, data, False))
        return files

    def test_constructor_does_not_load_a_native_model(self):
        with patch("drivers.sensors.AsyncPublisher.AudioTranscriber") as factory:
            publisher = self.publisher()
        factory.assert_not_called()
        self.assertIsNone(publisher.transcriber)

    def test_forkserver_initializes_the_model_only_in_the_child(self):
        context = multiprocessing.get_context("forkserver")
        queue = context.Queue()
        result = context.Queue()
        self.addCleanup(queue.close)
        self.addCleanup(result.close)
        publisher = self.publisher(queue)
        process = context.Process(
            target=initialize_in_child,
            args=(publisher, self.temp.name, result),
        )
        process.start()
        try:
            child_pid, model_pid = result.get(timeout=10)
            process.join(timeout=10)
            self.assertEqual(process.exitcode, 0)
            self.assertEqual(child_pid, model_pid)
            self.assertNotEqual(model_pid, os.getpid())
            self.assertIsNone(publisher.transcriber)
        finally:
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)
            process.close()

    def test_model_load_failure_is_retried_without_losing_the_scan(self):
        publisher = self.publisher(queue_poll_timeout=0.0)
        files = self.enqueue(publisher)
        transcriber = Mock()
        transcriber.transcribe.return_value = "apple peel"
        with patch(
            "drivers.sensors.AsyncPublisher.AudioTranscriber",
            side_effect=[RuntimeError("model unavailable"), transcriber],
        ):
            with self.assertLogs(level="ERROR"):
                publisher.initialize()
            self.assertEqual(
                publisher.data["AsyncPublisher"]["data"]["initialized"].value, 0
            )
            publisher.measure()
        self.assertEqual(
            publisher.data["AsyncPublisher"]["data"]["initialized"].value, 1
        )
        self.assertEqual(len(self.requests.uploads), 1)
        self.assertTrue(all(not Path(path).exists() for path in files.values()))

    def test_failed_scan_is_requeued_and_survives_restart(self):
        clock = FakeClock()
        publisher = self.publisher(
            clock=clock,
            jitter_fn=lambda _lo, _hi: 1.0,
            queue_poll_timeout=0.0,
        )
        files = self.enqueue(publisher)
        publisher.transcriber = Mock()
        publisher.transcriber.transcribe.side_effect = RuntimeError("bad audio")
        with self.assertLogs(level="ERROR"):
            publisher.measure()
        self.assertIn("synthetic-scan", publisher._pending)
        self.assertEqual(self.requests.uploads, [])
        self.assertTrue(all(Path(path).exists() for path in files.values()))
        self.assertIn("synthetic-scan", json.loads(self.cache.read_text()))

        restarted = self.publisher(clock=clock, queue_poll_timeout=0.0)
        with patch("drivers.sensors.AsyncPublisher.AudioTranscriber") as factory:
            factory.return_value.transcribe.return_value = "apple peel"
            restarted.initialize()
            restarted.measure()
        self.assertEqual(
            self.requests.uploads[0][1]["SoundController"]["data"]["TranscribedText"],
            "apple peel",
        )
        self.assertEqual(json.loads(self.cache.read_text()), {})
        self.assertTrue(all(not Path(path).exists() for path in files.values()))

    def test_generator_failure_does_not_kill_the_worker(self):
        def failed_segments():
            yield SimpleNamespace(text="partial")
            raise RuntimeError("inference failed during iteration")

        clock = FakeClock()
        publisher = self.publisher(
            clock=clock,
            jitter_fn=lambda _lo, _hi: 1.0,
            queue_poll_timeout=0.0,
        )
        self.enqueue(publisher)
        publisher.transcriber = AudioTranscriber.__new__(AudioTranscriber)
        publisher.transcriber.model = Mock()
        publisher.transcriber.model.transcribe.side_effect = [
            (failed_segments(), None),
            (iter([SimpleNamespace(text=" apple peel")]), None),
        ]
        worker = ThreadedDriver(publisher, publisher.data["AsyncPublisher"]["data"])
        send_request = self.requests.sendAPIRequest
        measure = publisher.measure
        iterations = 0

        def bounded_measure():
            nonlocal iterations
            iterations += 1
            self.assertLessEqual(iterations, 3, "The worker did not retry the scan")
            if iterations == 2:
                clock.advance(publisher.retry_base_seconds)
            measure()

        def upload_and_stop(files, data):
            worker.isRunning = False
            return send_request(files, data)

        with patch.object(
            self.requests, "sendAPIRequest", side_effect=upload_and_stop
        ):
            with patch.object(publisher, "measure", side_effect=bounded_measure):
                with patch("drivers.ThreadedDriver.sleep"):
                    with self.assertLogs(level="ERROR"):
                        worker.run()
        self.assertEqual(iterations, 2)
        self.assertEqual(len(self.requests.uploads), 1)
        self.assertEqual(
            self.requests.uploads[0][1]["SoundController"]["data"]["TranscribedText"],
            "apple peel",
        )
        self.assertTrue(publisher.dataQueue.empty())

    def test_files_are_deleted_only_after_server_acknowledgement(self):
        clock = FakeClock()
        publisher = self.publisher(
            clock=clock,
            jitter_fn=lambda _lo, _hi: 1.0,
            queue_poll_timeout=0.0,
        )
        files = self.enqueue(publisher)
        publisher.transcriber = Mock()
        publisher.transcriber.transcribe.return_value = "apple peel"
        self.requests.responses = [(False, 503, "unavailable"), (True, 200, "ok")]

        publisher.measure()
        self.assertTrue(all(Path(path).exists() for path in files.values()))
        self.assertIn("synthetic-scan", json.loads(self.cache.read_text()))

        # Before backoff expires, nothing is retried.
        publisher.measure()
        self.assertEqual(len(self.requests.uploads), 1)
        self.assertTrue(all(Path(path).exists() for path in files.values()))

        # Once backoff expires, upload retries without re-transcribing.
        clock.advance(publisher.retry_base_seconds)
        publisher.measure()
        self.assertEqual(publisher.transcriber.transcribe.call_count, 1)
        self.assertTrue(all(not Path(path).exists() for path in files.values()))
        self.assertEqual(json.loads(self.cache.read_text()), {})

    def test_failed_recording_does_not_block_other_queued_scans(self):
        clock = FakeClock()
        publisher = self.publisher(
            clock=clock,
            jitter_fn=lambda _lo, _hi: 1.0,
            queue_poll_timeout=0.0,
        )
        self.enqueue(publisher, "bad-audio")
        self.enqueue(publisher, "good-audio")
        publisher.transcriber = Mock()
        publisher.transcriber.transcribe.side_effect = [
            RuntimeError("bad audio"),
            "apple peel",
        ]
        with self.assertLogs(level="ERROR"):
            publisher.measure()
        publisher.measure()
        self.assertEqual(len(self.requests.uploads), 1)
        self.assertEqual(set(json.loads(self.cache.read_text())), {"bad-audio"})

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

    def test_offline_loop_does_not_rewrite_cache_and_backs_off_heartbeats(self):
        clock = FakeClock()
        publisher = self.publisher(
            clock=clock,
            jitter_fn=lambda _lo, _hi: 1.0,
            retry_base_seconds=5.0,
            retry_max_seconds=40.0,
            queue_poll_timeout=0.0,
        )
        files = self.enqueue(publisher)
        publisher.transcriber = Mock()
        publisher.transcriber.transcribe.return_value = "coffee grounds"
        self.requests.responses = [(False, -1, "connect error"), (True, 200, "ok")]
        self.requests.heartbeat_results = [False]

        with patch.object(
            publisher, "_persist_cache", wraps=publisher._persist_cache
        ) as persist:
            # First measure: persist on ingest + persist cached transcription.
            publisher.measure()
            self.assertEqual(persist.call_count, 2)
            self.assertFalse(publisher.isConnected)
            self.assertEqual(self.requests.heartbeat_calls, 1)

            # Simulate 300 seconds offline with 1s measure ticks: zero extra disk writes
            # and zero Whisper re-transcriptions.
            for _ in range(300):
                clock.advance(1.0)
                publisher.measure()

            self.assertEqual(persist.call_count, 2)
            self.assertEqual(publisher.transcriber.transcribe.call_count, 1)
            self.assertEqual(len(self.requests.uploads), 1)
            # Backoff sequence: 5, 10, 20, 40, 40, 40, 40, 40, 40 -> ~9 heartbeats in 300s
            self.assertLess(self.requests.heartbeat_calls, 15)

            # Connectivity returns: next due heartbeat succeeds and uploads without re-transcribing.
            self.requests.heartbeat_results = [True]
            clock.advance(40.0)
            publisher.measure()

            self.assertTrue(publisher.isConnected)
            self.assertEqual(publisher.transcriber.transcribe.call_count, 1)
            self.assertEqual(len(self.requests.uploads), 2)
            self.assertEqual(persist.call_count, 3)  # ACK removal write
            self.assertEqual(json.loads(self.cache.read_text()), {})
            self.assertTrue(all(not Path(path).exists() for path in files.values()))

    def test_cached_transcription_survives_retries_and_restart_even_when_empty(self):
        clock = FakeClock()
        publisher = self.publisher(
            clock=clock,
            jitter_fn=lambda _lo, _hi: 1.0,
            queue_poll_timeout=0.0,
        )
        files = self.enqueue(publisher)
        publisher.transcriber = Mock()
        publisher.transcriber.transcribe.return_value = ""
        self.requests.responses = [(False, 500, "server error"), (True, 200, "ok")]

        publisher.measure()
        self.assertEqual(publisher.transcriber.transcribe.call_count, 1)
        cached = json.loads(self.cache.read_text())
        self.assertTrue(cached["synthetic-scan"]["transcribed"])

        # Simulate process restart: cached silent transcription must not re-run Whisper.
        restarted = self.publisher(clock=clock, queue_poll_timeout=0.0)
        with patch("drivers.sensors.AsyncPublisher.AudioTranscriber") as factory:
            restarted.initialize()
            restarted.measure()
        factory.return_value.transcribe.assert_not_called()
        self.assertEqual(len(self.requests.uploads), 2)
        self.assertEqual(
            self.requests.uploads[1][1]["SoundController"]["data"]["TranscribedText"],
            "",
        )
        self.assertTrue(all(not Path(path).exists() for path in files.values()))

    def test_non_user_triggered_scan_does_not_leak_previous_transcription(self):
        clock = FakeClock()
        publisher = self.publisher(clock=clock, queue_poll_timeout=0.0)
        publisher.transcriber = Mock()
        publisher.transcriber.transcribe.return_value = "banana peel"
        self.requests.responses = [(True, 200, "ok"), (True, 200, "ok")]

        self.enqueue(publisher, "scan-user", user_trigger=True)
        publisher.measure()
        self.enqueue(publisher, "scan-auto", user_trigger=False)
        publisher.measure()

        self.assertEqual(publisher.transcriber.transcribe.call_count, 1)
        self.assertEqual(
            self.requests.uploads[0][1]["SoundController"]["data"]["TranscribedText"],
            "banana peel",
        )
        self.assertEqual(
            self.requests.uploads[1][1]["SoundController"]["data"]["TranscribedText"],
            "",
        )

    def test_exponential_backoff_with_jitter_is_per_item_and_capped(self):
        clock = FakeClock()
        publisher = self.publisher(
            clock=clock,
            jitter_fn=lambda _lo, _hi: 1.1,
            retry_base_seconds=5.0,
            retry_max_seconds=20.0,
            queue_poll_timeout=0.0,
        )
        publisher.transcriber = Mock()
        publisher.transcriber.transcribe.return_value = "apple core"
        self.requests.responses = [
            (False, 500, "err 1"),
            (False, 429, "rate limited"),
            (False, 503, "err 3"),
            (False, 502, "err 4"),
        ]

        self.enqueue(publisher, "scan-a")
        with patch.object(
            publisher, "_persist_cache", wraps=publisher._persist_cache
        ) as persist:
            # Attempt 1 -> 5.0 * 1.1 = 5.5s
            publisher.measure()
            self.assertAlmostEqual(
                publisher._pending["scan-a"]["next_attempt_at"], 1005.5
            )
            self.assertEqual(persist.call_count, 2)  # ingest + transcription

            # New scan-b arrives while scan-a is backing off -> scan-b runs immediately.
            self.requests.responses.insert(0, (True, 200, "ok"))
            self.enqueue(publisher, "scan-b", user_trigger=False)
            publisher.measure()
            self.assertNotIn("scan-b", publisher._pending)
            self.assertIn("scan-a", publisher._pending)

            # Advance to scan-a attempt 2 -> 10.0 * 1.1 = 11.0s
            clock.advance(5.5)
            publisher.measure()
            self.assertAlmostEqual(
                publisher._pending["scan-a"]["next_attempt_at"], 1016.5
            )

            # Attempt 3 -> 20.0 * 1.1 = 22.0s (capped at retry_max_seconds)
            clock.advance(11.0)
            publisher.measure()
            self.assertAlmostEqual(
                publisher._pending["scan-a"]["next_attempt_at"], 1038.5
            )

            # Attempt 4 -> still capped at 20.0 * 1.1 = 22.0s
            clock.advance(22.0)
            publisher.measure()
            self.assertAlmostEqual(
                publisher._pending["scan-a"]["next_attempt_at"], 1060.5
            )

            # Whisper ran only once for scan-a across all 4 upload attempts.
            self.assertEqual(publisher.transcriber.transcribe.call_count, 1)

    def test_terminal_4xx_dead_letters_without_deleting_media_or_retrying(self):
        for status_code in (400, 422):
            with self.subTest(status_code=status_code):
                clock = FakeClock()
                self.requests.uploads.clear()
                self.requests.responses = [(False, status_code, "bad schema")]
                publisher = self.publisher(
                    clock=clock,
                    jitter_fn=lambda _lo, _hi: 1.0,
                    queue_poll_timeout=0.0,
                )
                uid = f"scan-{status_code}"
                files = self.enqueue(publisher, uid)
                publisher.transcriber = Mock()
                publisher.transcriber.transcribe.return_value = "eggshells"

                with self.assertLogs(level="ERROR"):
                    publisher.measure()

                self.assertNotIn(uid, publisher._pending)
                cached = json.loads(self.cache.read_text())
                self.assertEqual(cached[uid]["status"], STATUS_DEAD_LETTER)
                self.assertEqual(cached[uid]["lastResponseCode"], status_code)
                # Preserve local media files until server acknowledges.
                self.assertTrue(all(Path(p).exists() for p in files.values()))

                # Advancing clock does not retry dead-lettered records.
                clock.advance(36000.0)
                publisher.measure()
                self.assertEqual(len(self.requests.uploads), 1)
                self.assertEqual(publisher.transcriber.transcribe.call_count, 1)

                # Restarting also does not re-queue dead-lettered records.
                restarted = self.publisher(clock=clock, queue_poll_timeout=0.0)
                restarted.transcriber = Mock()
                restarted.initialize()
                self.assertNotIn(uid, restarted._pending)
                restarted.measure()
                self.assertEqual(len(self.requests.uploads), 1)

    def test_missing_media_file_dead_letters_without_crashing_or_deleting_rest(self):
        clock = FakeClock()
        publisher = self.publisher(clock=clock, queue_poll_timeout=0.0)
        files = self.enqueue(publisher, "scan-missing")
        Path(files["colorImage"]).unlink()
        publisher.transcriber = Mock()

        with self.assertLogs(level="ERROR"):
            publisher.measure()

        self.assertEqual(self.requests.uploads, [])
        publisher.transcriber.transcribe.assert_not_called()
        self.assertNotIn("scan-missing", publisher._pending)
        cached = json.loads(self.cache.read_text())
        self.assertEqual(cached["scan-missing"]["status"], STATUS_DEAD_LETTER)
        # All remaining media files stay intact.
        for key, path in files.items():
            if key != "colorImage":
                self.assertTrue(Path(path).exists())

    def test_repeated_transcription_errors_dead_letter_at_cap_and_preserve_media(self):
        clock = FakeClock()
        publisher = self.publisher(
            clock=clock,
            jitter_fn=lambda _lo, _hi: 1.0,
            retry_base_seconds=5.0,
            max_transcription_attempts=3,
            queue_poll_timeout=0.0,
        )
        files = self.enqueue(publisher, "scan-corrupt-wav")
        publisher.transcriber = Mock()
        publisher.transcriber.transcribe.side_effect = RuntimeError("corrupt wav")

        with self.assertLogs(level="ERROR"):
            publisher.measure()  # attempt 1 -> backoff 5s
            self.assertIn("scan-corrupt-wav", publisher._pending)
            clock.advance(5.0)
            publisher.measure()  # attempt 2 -> backoff 10s
            self.assertIn("scan-corrupt-wav", publisher._pending)
            clock.advance(10.0)
            publisher.measure()  # attempt 3 -> dead-letter

        self.assertNotIn("scan-corrupt-wav", publisher._pending)
        cached = json.loads(self.cache.read_text())
        self.assertEqual(cached["scan-corrupt-wav"]["status"], STATUS_DEAD_LETTER)
        self.assertTrue(all(Path(p).exists() for p in files.values()))
        self.assertEqual(publisher.transcriber.transcribe.call_count, 3)

    def test_auth_blocked_401_backs_off_without_heartbeat_loop_and_wakes_on_new_key(self):
        clock = FakeClock()
        publisher = self.publisher(
            clock=clock,
            jitter_fn=lambda _lo, _hi: 1.0,
            auth_backoff_base_seconds=60.0,
            auth_backoff_max_seconds=900.0,
            queue_poll_timeout=0.0,
        )
        files = self.enqueue(publisher, "scan-auth")
        publisher.transcriber = Mock()
        publisher.transcriber.transcribe.return_value = "orange peel"
        # Heartbeat succeeds (unauthenticated), but /api/scan returns 401.
        self.requests.heartbeat_results = [True]
        self.requests.responses = [
            (False, 401, "Unauthorized"),
            (False, 401, "Unauthorized"),
            (True, 200, "ok"),
        ]

        with patch.object(
            publisher, "_persist_cache", wraps=publisher._persist_cache
        ) as persist:
            publisher.measure()
            # Writes: ingest + transcription + transition to auth_blocked.
            self.assertEqual(persist.call_count, 3)
            self.assertEqual(self.requests.heartbeat_calls, 0)
            self.assertEqual(
                publisher._pending["scan-auth"]["status"], STATUS_AUTH_BLOCKED
            )
            self.assertAlmostEqual(
                publisher._pending["scan-auth"]["next_attempt_at"], 1060.0
            )
            self.assertEqual(
                json.loads(self.cache.read_text())["scan-auth"]["status"],
                STATUS_AUTH_BLOCKED,
            )

            # Before auth backoff expires, nothing runs and cache is not rewritten.
            clock.advance(30.0)
            publisher.measure()
            self.assertEqual(len(self.requests.uploads), 1)
            self.assertEqual(persist.call_count, 3)

            # At 60s, retry fails with 401 again -> 120s backoff, 0 extra cache writes, 0 re-transcriptions.
            clock.advance(30.0)
            publisher.measure()
            self.assertEqual(len(self.requests.uploads), 2)
            self.assertEqual(publisher.transcriber.transcribe.call_count, 1)
            self.assertEqual(persist.call_count, 3)
            self.assertAlmostEqual(
                publisher._pending["scan-auth"]["next_attempt_at"], 1180.0
            )

            # Simulate credential update (BLE or self-enrollment): unblocks immediately!
            self.requests.next_api_key = "fixture-key-2"
            clock.advance(1.0)
            publisher.measure()

            self.assertEqual(len(self.requests.uploads), 3)
            self.assertEqual(publisher.transcriber.transcribe.call_count, 1)
            self.assertEqual(json.loads(self.cache.read_text()), {})
            self.assertTrue(all(not Path(p).exists() for p in files.values()))

    def test_measure_blocks_on_queue_get_with_bounded_timeout(self):
        clock = FakeClock()
        rec_queue = RecordingQueue()
        publisher = self.publisher(
            queue=rec_queue,
            clock=clock,
            jitter_fn=lambda _lo, _hi: 1.0,
            retry_base_seconds=5.0,
            queue_poll_timeout=1.0,
        )

        # Idle queue waits for queue_poll_timeout.
        publisher.measure()
        self.assertEqual(rec_queue.get_timeouts, [1.0])

        # Pending item due in 5.0s caps wait to queue_poll_timeout (1.0s).
        publisher.transcriber = Mock()
        publisher.transcriber.transcribe.return_value = "carrot"
        self.requests.responses = [(False, 503, "down")]
        self.enqueue(publisher, "scan-wait")
        publisher.measure()  # processes and schedules next_attempt_at = 1005.0

        publisher.measure()
        self.assertEqual(rec_queue.get_timeouts[-1], 1.0)

        # Pending item due in 0.3s waits only 0.3s.
        clock.advance(4.7)
        publisher.measure()
        self.assertAlmostEqual(rec_queue.get_timeouts[-1], 0.3)


class RequestHandlerStatusCodeTests(unittest.TestCase):
    def test_non_json_error_response_preserves_http_status_code(self):
        class FakeNonJsonResponse:
            status_code = 502
            text = "<html>Bad Gateway</html>"

            def json(self):
                raise ValueError("No JSON")

        class FakeClient:
            def __init__(self, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def post(self, endpoint, files=None, data=None):
                for _, handle in files or []:
                    handle.close()
                return FakeNonJsonResponse()

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            file_names = {}
            for field in (
                "colorImage",
                "depthImage",
                "heatmapImage",
                "topologyMap",
                "voiceRecording",
            ):
                p = tmp_path / f"{field}.dat"
                p.write_bytes(b"synthetic")
                file_names[field] = str(p)
            sensor_data = {
                "NAU7802": {"data": {"weight": 1.0, "weight_delta": 0.5}},
                "BME688": {
                    "data": {
                        "temperature(c)": 20.0,
                        "pressure(kpa)": 101.0,
                        "humidity(%rh)": 50.0,
                        "iaq": 25.0,
                        "CO2-eq": 500.0,
                        "bVOC-eq": 0.5,
                    }
                },
                "SoundController": {"data": {"TranscribedText": "test"}},
                "DriverManager": {"data": {"userTrigger": True}},
            }
            env = {
                "ENDPOINT": "api.example.invalid",
                "PORT": "443",
                "FASTAPI_KEY": "fixture-key",
            }
            with (
                patch.dict(os.environ, env, clear=True),
                patch("helpers.read_cpu_serial", return_value="fixture-0001"),
                patch("helpers.httpx.Client", FakeClient),
            ):
                manager = DeviceKeyManager(data_dir=str(tmp_path), environ=env)
                handler = RequestHandler(dataDir=str(tmp_path), key_manager=manager)
                ok, status_code, body = handler.sendAPIRequest(file_names, sensor_data)

        self.assertFalse(ok)
        self.assertEqual(status_code, 502)
        self.assertEqual(body, "<html>Bad Gateway</html>")


if __name__ == "__main__":
    unittest.main()
