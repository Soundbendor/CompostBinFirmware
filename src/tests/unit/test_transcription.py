"""Transcription lifecycle, SQLite offline queue, and upload retries without hardware."""

import json
import multiprocessing
import os
from pathlib import Path
from queue import Empty, Queue
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

from drivers.DeviceKeyManager import DeviceKeyManager
from drivers.sensors.AsyncPublisher import AsyncPublisher, DEFAULT_WORKER_NICE
from drivers.sensors.AudioTranscriber import (
    AudioTranscriber,
    DEFAULT_CPU_THREADS,
    DEFAULT_MODEL_NAME,
    DEFAULT_VAD_OPTIONS,
    REQUIRED_MODEL_FILES,
    REQUIRED_VAD_FILES,
)
from drivers.ThreadedDriver import ThreadedDriver
from helpers import RequestHandler
from helpers.scan_queue import BackoffConfig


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
        self.apiKey = "fixture-key-1"
        self.next_api_key = None

    def sendAPIRequest(self, files, data):
        self.uploads.append((files, data))
        if len(self.responses) > 1:
            return self.responses.pop(0)
        return self.responses[0]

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


class FakeSessionOptions:
    def __init__(self):
        self.intra_op_num_threads = None
        self.inter_op_num_threads = None
        self.graph_optimization_level = None


def build_fake_ort():
    return SimpleNamespace(
        SessionOptions=FakeSessionOptions,
        GraphOptimizationLevel=SimpleNamespace(ORT_ENABLE_ALL="ORT_ENABLE_ALL"),
    )


class UnpicklableModel:
    def __init__(self, *args, **kwargs):
        self.pid = os.getpid()

    def with_vad(self, vad, **kwargs):
        self.vad = vad
        return self

    def __getstate__(self):
        raise TypeError("A native model must not cross a process boundary")


def create_fake_model_files(root_dir):
    root = Path(root_dir)
    model_dir = root / "asr"
    vad_dir = root / "vad"
    model_dir.mkdir(parents=True, exist_ok=True)
    vad_dir.mkdir(parents=True, exist_ok=True)
    for filename in REQUIRED_MODEL_FILES:
        (model_dir / filename).write_bytes(b"synthetic model fixture")
    for filename in REQUIRED_VAD_FILES:
        (vad_dir / filename).write_bytes(b"synthetic vad fixture")
    return str(model_dir), str(vad_dir)


def make_synthetic_waveform(*, duration_s=0.1, freq_hz=440.0, amplitude=0.2):
    n = int(round(16000 * duration_s))
    if n == 0:
        return np.zeros(0, dtype=np.float32)
    t = np.arange(n, dtype=np.float32) / 16000.0
    return (amplitude * np.sin(2.0 * np.pi * freq_hz * t)).astype(np.float32)


def initialize_in_child(publisher, model_dir, vad_dir, result):
    fake_onnx_asr = SimpleNamespace(
        load_model=lambda *args, **kwargs: UnpicklableModel(*args, **kwargs),
        load_vad=lambda *args, **kwargs: SimpleNamespace(kind="silero"),
    )
    with patch.dict(
        os.environ, {"ASR_MODEL_PATH": model_dir, "VAD_MODEL_PATH": vad_dir}
    ):
        with patch.dict(
            "sys.modules",
            {"onnx_asr": fake_onnx_asr, "onnxruntime": build_fake_ort()},
        ):
            publisher.initialize()
            try:
                result.put((os.getpid(), publisher.transcriber.model.pid))
            finally:
                publisher.kill()


class AudioTranscriberTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.model_dir, self.vad_dir = create_fake_model_files(self.temp.name)
        self.vad_model = Mock(name="vad_attached_model")
        self.base_model = Mock(name="base_model")
        self.base_model.with_vad.return_value = self.vad_model
        self.load_model = Mock(return_value=self.base_model)
        self.load_vad = Mock(return_value=SimpleNamespace(kind="silero"))
        self.fake_ort = build_fake_ort()
        patcher = patch.dict(
            "sys.modules",
            {
                "onnx_asr": SimpleNamespace(
                    load_model=self.load_model,
                    load_vad=self.load_vad,
                ),
                "onnxruntime": self.fake_ort,
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_loads_only_a_local_cpu_int8_parakeet_model_with_silero_vad(self):
        with patch.dict(os.environ, {"ASR_CPU_THREADS": "2"}, clear=False):
            transcriber = AudioTranscriber(self.model_dir, self.vad_dir)

        self.load_model.assert_called_once()
        args, kwargs = self.load_model.call_args
        self.assertEqual(args, (DEFAULT_MODEL_NAME,))
        self.assertEqual(kwargs["path"], self.model_dir)
        self.assertEqual(kwargs["quantization"], "int8")
        self.assertEqual(kwargs["providers"], ["CPUExecutionProvider"])
        self.assertEqual(kwargs["sess_options"].intra_op_num_threads, 2)
        self.assertEqual(kwargs["sess_options"].inter_op_num_threads, 1)
        self.assertEqual(
            kwargs["sess_options"].graph_optimization_level, "ORT_ENABLE_ALL"
        )

        self.load_vad.assert_called_once()
        vad_args, vad_kwargs = self.load_vad.call_args
        self.assertEqual(vad_args, ("silero",))
        self.assertEqual(vad_kwargs["path"], self.vad_dir)
        self.assertEqual(vad_kwargs["providers"], ["CPUExecutionProvider"])
        self.assertEqual(vad_kwargs["sess_options"].intra_op_num_threads, 1)

        self.base_model.with_vad.assert_called_once_with(
            self.load_vad.return_value, **DEFAULT_VAD_OPTIONS
        )
        self.assertIs(transcriber.model, self.vad_model)

    def test_missing_model_never_falls_back_to_a_download(self):
        with self.assertRaises(FileNotFoundError):
            AudioTranscriber(str(Path(self.temp.name) / "missing"), self.vad_dir)
        self.load_model.assert_not_called()
        self.load_vad.assert_not_called()

    def test_missing_required_parakeet_file_never_falls_back_to_a_download(self):
        (Path(self.model_dir) / "vocab.txt").unlink()
        with self.assertRaises(FileNotFoundError):
            AudioTranscriber(self.model_dir, self.vad_dir)
        self.load_model.assert_not_called()

    def test_missing_silero_vad_file_never_falls_back_to_a_download(self):
        (Path(self.vad_dir) / "silero_vad.onnx").unlink()
        with self.assertRaises(FileNotFoundError):
            AudioTranscriber(self.model_dir, self.vad_dir)
        self.load_model.assert_not_called()
        self.load_vad.assert_not_called()

    def test_deprecated_whisper_env_vars_and_invalid_thread_counts_are_safe(self):
        with (
            patch.dict(
                os.environ,
                {
                    "ASR_MODEL_PATH": "",
                    "WHISPER_MODEL_PATH": self.model_dir,
                    "VAD_MODEL_PATH": self.vad_dir,
                    "ASR_CPU_THREADS": "",
                    "WHISPER_CPU_THREADS": "not-a-number",
                },
                clear=False,
            ),
            self.assertLogs(level="WARNING"),
        ):
            transcriber = AudioTranscriber()
        self.assertEqual(transcriber.cpu_threads, DEFAULT_CPU_THREADS)

    def test_consumes_vad_segments_and_passes_preprocessed_float32_waveform(self):
        input_audio = make_synthetic_waveform()
        self.vad_model.recognize.return_value = iter(
            [SimpleNamespace(text=" apple"), SimpleNamespace(text=" peel ")]
        )
        transcriber = AudioTranscriber(self.model_dir, self.vad_dir)
        self.assertEqual(
            transcriber.transcribe(input_audio, sample_rate=16000), "apple peel"
        )

        self.vad_model.recognize.assert_called_once()
        waveform = self.vad_model.recognize.call_args.args[0]
        self.assertIsInstance(waveform, np.ndarray)
        self.assertEqual(waveform.dtype, np.float32)
        self.assertEqual(
            self.vad_model.recognize.call_args.kwargs, {"sample_rate": 16000}
        )

    def test_silence_and_empty_audio_return_empty_string(self):
        silence = make_synthetic_waveform(amplitude=0.0)
        self.vad_model.recognize.return_value = iter([])
        transcriber = AudioTranscriber(self.model_dir, self.vad_dir)
        self.assertEqual(transcriber.transcribe(silence, sample_rate=16000), "")

        empty_audio = make_synthetic_waveform(duration_s=0.0)
        self.vad_model.recognize.reset_mock()
        self.assertEqual(transcriber.transcribe(empty_audio, sample_rate=16000), "")
        self.vad_model.recognize.assert_not_called()

    def test_non_vad_string_return_contract(self):
        input_audio = make_synthetic_waveform()
        self.base_model.recognize.return_value = " coffee grounds "
        transcriber = AudioTranscriber(self.model_dir, use_vad=False)
        self.assertEqual(
            transcriber.transcribe(input_audio, sample_rate=16000), "coffee grounds"
        )
        self.load_vad.assert_not_called()


class PublisherTranscriptionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.model_dir, self.vad_dir = create_fake_model_files(root)
        self.data_dir = root / "data"
        self.data_dir.mkdir()
        (root / "src").mkdir()
        self.previous_dir = Path.cwd()
        os.chdir(root / "src")
        self.addCleanup(os.chdir, self.previous_dir)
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
        nice_patcher = patch("drivers.sensors.AsyncPublisher.os.nice", return_value=0)
        self.nice_mock = nice_patcher.start()
        self.addCleanup(nice_patcher.stop)

    def publisher(self, queue=None, **kwargs):
        publisher = AsyncPublisher(queue if queue is not None else Queue(), **kwargs)
        publisher.data = {"AsyncPublisher": {"data": publisher.createDataDict()}}
        self.addCleanup(publisher.kill)
        return publisher

    def enqueue(self, publisher, uid="synthetic-scan", *, with_audio=True):
        files = {}
        for field in [
            "colorImage",
            "depthImage",
            "heatmapImage",
            "topologyMap",
        ]:
            path = self.data_dir / f"{uid}-{field}"
            path.write_bytes(b"synthetic fixture")
            files[field] = str(path)
        data = {
            "SoundController": {"data": {"TranscribedText": ""}},
        }
        audio_payload = (make_synthetic_waveform(), 16000) if with_audio else None
        publisher.dataQueue.put((uid, files, data, audio_payload))
        return files

    def test_constructor_does_not_load_a_native_model_or_sqlite_connection(self):
        with patch("drivers.sensors.AsyncPublisher.AudioTranscriber") as factory:
            publisher = self.publisher()
        factory.assert_not_called()
        self.assertIsNone(publisher.transcriber)
        self.assertIsNone(publisher.queue)

    def test_forkserver_initializes_the_model_only_in_the_child(self):
        context = multiprocessing.get_context("forkserver")
        queue = context.Queue()
        result = context.Queue()
        self.addCleanup(queue.close)
        self.addCleanup(result.close)
        publisher = self.publisher(queue)
        process = context.Process(
            target=initialize_in_child,
            args=(publisher, self.model_dir, self.vad_dir, result),
        )
        process.start()
        try:
            child_pid, model_pid = result.get(timeout=10)
            process.join(timeout=10)
            self.assertEqual(process.exitcode, 0)
            self.assertEqual(child_pid, model_pid)
            self.assertNotEqual(model_pid, os.getpid())
            self.assertIsNone(publisher.transcriber)
            self.assertIsNone(publisher.queue)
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

    def test_transient_transcription_failure_retries_in_memory_and_succeeds(self):
        clock = FakeClock()
        publisher = self.publisher(
            clock=clock,
            jitter_fn=lambda _lo, _hi: 1.0,
            queue_poll_timeout=0.0,
        )
        files = self.enqueue(publisher)
        publisher.transcriber = Mock()
        publisher.transcriber.transcribe.side_effect = [
            RuntimeError("bad audio"),
            "apple peel",
        ]
        with self.assertLogs(level="ERROR"):
            publisher.measure()
        self.assertEqual(publisher.queue.pending_uids(), {"synthetic-scan"})
        self.assertIn("synthetic-scan", publisher._pending_audio)
        self.assertEqual(self.requests.uploads, [])
        self.assertTrue(all(Path(path).exists() for path in files.values()))

        clock.advance(publisher.backoff.retry_base_seconds)
        publisher.measure()
        self.assertEqual(
            self.requests.uploads[0][1]["SoundController"]["data"]["TranscribedText"],
            "apple peel",
        )
        self.assertEqual(publisher.queue.pending_uids(), set())
        self.assertNotIn("synthetic-scan", publisher._pending_audio)
        self.assertTrue(all(not Path(path).exists() for path in files.values()))

    def test_failed_scan_survives_restart_with_empty_transcription_when_ram_audio_lost(self):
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
        self.assertEqual(publisher.queue.pending_uids(), {"synthetic-scan"})
        self.assertEqual(self.requests.uploads, [])
        self.assertTrue(all(Path(path).exists() for path in files.values()))

        # Simulate container restart before ASR succeeded: in-memory audio is gone,
        # so the visual/spatial scan still uploads cleanly with empty transcription.
        publisher.kill()
        restarted = self.publisher(clock=clock, queue_poll_timeout=0.0)
        with patch("drivers.sensors.AsyncPublisher.AudioTranscriber") as factory:
            restarted.initialize()
            with self.assertLogs(level="WARNING"):
                restarted.measure()
        factory.return_value.transcribe.assert_not_called()
        self.assertEqual(
            self.requests.uploads[0][1]["SoundController"]["data"]["TranscribedText"],
            "",
        )
        self.assertEqual(restarted.queue.pending_uids(), set())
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
        publisher.transcriber.model.recognize.side_effect = [
            failed_segments(),
            iter([SimpleNamespace(text=" apple peel")]),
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
                clock.advance(publisher.backoff.retry_base_seconds)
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

    def test_files_deleted_only_after_ack_and_transcription_not_recomputed(self):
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
        self.assertEqual(publisher.queue.pending_uids(), {"synthetic-scan"})

        # Before backoff expires, nothing is retried.
        publisher.measure()
        self.assertEqual(len(self.requests.uploads), 1)

        # Once backoff expires, upload retries without re-transcribing.
        clock.advance(publisher.backoff.retry_base_seconds)
        publisher.measure()
        self.assertEqual(publisher.transcriber.transcribe.call_count, 1)
        self.assertTrue(all(not Path(path).exists() for path in files.values()))
        self.assertEqual(publisher.queue.pending_uids(), set())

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
        clock.advance(publisher.backoff.retry_base_seconds)
        publisher.measure()
        self.assertEqual(len(self.requests.uploads), 1)
        self.assertEqual(publisher.queue.pending_uids(), {"bad-audio"})

    def test_offline_outage_does_zero_sqlite_writes_and_backs_off(self):
        clock = FakeClock()
        publisher = self.publisher(
            clock=clock,
            jitter_fn=lambda _lo, _hi: 1.0,
            backoff=BackoffConfig(retry_base_seconds=5.0, retry_max_seconds=40.0),
            queue_poll_timeout=0.0,
        )
        files = self.enqueue(publisher)
        publisher.transcriber = Mock()
        publisher.transcriber.transcribe.return_value = "coffee grounds"
        self.requests.responses = [(False, -1, "connect error")]

        publisher.measure()
        db_changes_after_first = publisher.queue._conn.total_changes
        self.assertEqual(len(self.requests.uploads), 1)

        # Simulate 300 seconds offline: zero extra DB writes, zero re-transcriptions,
        # and capped exponential retry frequency (~9 attempts, not 300).
        for _ in range(300):
            clock.advance(1.0)
            publisher.measure()

        self.assertEqual(publisher.queue._conn.total_changes, db_changes_after_first)
        self.assertEqual(publisher.transcriber.transcribe.call_count, 1)
        self.assertLess(len(self.requests.uploads), 15)

        # Network recovers: next due attempt uploads without re-transcribing and cleans up.
        self.requests.responses = [(True, 200, "ok")]
        clock.advance(40.0)
        publisher.measure()
        self.assertEqual(publisher.transcriber.transcribe.call_count, 1)
        self.assertEqual(publisher.queue.pending_uids(), set())
        self.assertTrue(all(not Path(path).exists() for path in files.values()))

    def test_cached_empty_transcription_survives_restart(self):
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
        publisher.kill()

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

    def test_subsequent_scan_does_not_leak_previous_transcription(self):
        clock = FakeClock()
        publisher = self.publisher(clock=clock, queue_poll_timeout=0.0)
        publisher.transcriber = Mock()
        publisher.transcriber.transcribe.side_effect = ["banana peel", ""]
        self.requests.responses = [(True, 200, "ok"), (True, 200, "ok")]

        self.enqueue(publisher, "scan-first")
        publisher.measure()
        self.enqueue(publisher, "scan-silent")
        publisher.measure()

        self.assertEqual(publisher.transcriber.transcribe.call_count, 2)
        self.assertEqual(
            self.requests.uploads[0][1]["SoundController"]["data"]["TranscribedText"],
            "banana peel",
        )
        self.assertEqual(
            self.requests.uploads[1][1]["SoundController"]["data"]["TranscribedText"],
            "",
        )

    def test_terminal_4xx_and_missing_files_dead_letter_without_deleting_media(self):
        for status_code in (400, 422):
            with self.subTest(status_code=status_code):
                clock = FakeClock()
                self.requests.uploads.clear()
                self.requests.responses = [(False, status_code, "bad schema")]
                publisher = self.publisher(clock=clock, queue_poll_timeout=0.0)
                uid = f"scan-{status_code}"
                files = self.enqueue(publisher, uid)
                publisher.transcriber = Mock()
                publisher.transcriber.transcribe.return_value = "eggshells"

                with self.assertLogs(level="ERROR"):
                    publisher.measure()

                self.assertEqual(publisher.queue.pending_uids(), set())
                self.assertIn(uid, publisher.queue.dead_letter_uids())
                self.assertTrue(all(Path(p).exists() for p in files.values()))

                clock.advance(36000.0)
                publisher.measure()
                self.assertEqual(len(self.requests.uploads), 1)

        # Missing media file dead-letters without crashing or deleting remaining files.
        clock = FakeClock()
        self.requests.uploads.clear()
        publisher = self.publisher(clock=clock, queue_poll_timeout=0.0)
        files = self.enqueue(publisher, "scan-missing")
        Path(files["colorImage"]).unlink()
        publisher.transcriber = Mock()
        with self.assertLogs(level="ERROR"):
            publisher.measure()
        self.assertEqual(self.requests.uploads, [])
        self.assertIn("scan-missing", publisher.queue.dead_letter_uids())
        for key, path in files.items():
            if key != "colorImage":
                self.assertTrue(Path(path).exists())

    def test_repeated_transcription_errors_degrade_to_empty_transcription_and_upload(self):
        clock = FakeClock()
        publisher = self.publisher(
            clock=clock,
            jitter_fn=lambda _lo, _hi: 1.0,
            backoff=BackoffConfig(retry_base_seconds=5.0),
            max_transcription_attempts=3,
            queue_poll_timeout=0.0,
        )
        files = self.enqueue(publisher, "scan-bad-asr")
        publisher.transcriber = Mock()
        publisher.transcriber.transcribe.side_effect = RuntimeError("corrupt audio")

        with self.assertLogs(level="ERROR"):
            publisher.measure()
            clock.advance(5.0)
            publisher.measure()
            clock.advance(10.0)
            publisher.measure()

        self.assertEqual(publisher.transcriber.transcribe.call_count, 3)
        self.assertEqual(publisher.queue.dead_letter_uids(), set())
        self.assertEqual(publisher.queue.pending_uids(), set())
        self.assertNotIn("scan-bad-asr", publisher._pending_audio)
        self.assertEqual(len(self.requests.uploads), 1)
        self.assertEqual(
            self.requests.uploads[0][1]["SoundController"]["data"]["TranscribedText"],
            "",
        )
        self.assertTrue(all(not Path(p).exists() for p in files.values()))

    def test_auth_blocked_401_backs_off_and_wakes_immediately_on_new_key(self):
        clock = FakeClock()
        publisher = self.publisher(
            clock=clock,
            jitter_fn=lambda _lo, _hi: 1.0,
            backoff=BackoffConfig(auth_base_seconds=60.0, auth_max_seconds=900.0),
            queue_poll_timeout=0.0,
        )
        files = self.enqueue(publisher, "scan-auth")
        publisher.transcriber = Mock()
        publisher.transcriber.transcribe.return_value = "orange peel"
        self.requests.responses = [
            (False, 401, "Unauthorized"),
            (False, 401, "Unauthorized"),
            (True, 200, "ok"),
        ]

        publisher.measure()
        db_changes = publisher.queue._conn.total_changes
        self.assertTrue(publisher.queue.has_auth_blocked())

        clock.advance(30.0)
        publisher.measure()
        self.assertEqual(len(self.requests.uploads), 1)
        self.assertEqual(publisher.queue._conn.total_changes, db_changes)

        clock.advance(30.0)
        publisher.measure()
        self.assertEqual(len(self.requests.uploads), 2)
        self.assertEqual(publisher.transcriber.transcribe.call_count, 1)
        self.assertEqual(publisher.queue._conn.total_changes, db_changes)

        # Updating credentials wakes the auth-blocked scan immediately.
        self.requests.next_api_key = "fixture-key-2"
        clock.advance(1.0)
        publisher.measure()
        self.assertEqual(len(self.requests.uploads), 3)
        self.assertEqual(publisher.transcriber.transcribe.call_count, 1)
        self.assertEqual(publisher.queue.pending_uids(), set())
        self.assertTrue(all(not Path(p).exists() for p in files.values()))

    def test_measure_blocks_on_queue_get_with_bounded_timeout(self):
        clock = FakeClock()
        rec_queue = RecordingQueue()
        publisher = self.publisher(
            queue=rec_queue,
            clock=clock,
            jitter_fn=lambda _lo, _hi: 1.0,
            backoff=BackoffConfig(retry_base_seconds=5.0),
            queue_poll_timeout=1.0,
        )

        publisher.measure()
        self.assertEqual(rec_queue.get_timeouts, [1.0])

        publisher.transcriber = Mock()
        publisher.transcriber.transcribe.return_value = "carrot"
        self.requests.responses = [(False, 503, "down")]
        self.enqueue(publisher, "scan-wait")
        publisher.measure()

        publisher.measure()
        self.assertEqual(rec_queue.get_timeouts[-1], 1.0)

        clock.advance(4.7)
        publisher.measure()
        self.assertAlmostEqual(rec_queue.get_timeouts[-1], 0.3)

    def test_initialize_lowers_worker_cpu_priority(self):
        publisher = self.publisher(queue_poll_timeout=0.0)
        with patch("drivers.sensors.AsyncPublisher.AudioTranscriber"):
            publisher.initialize()
        self.assertEqual(
            [call.args[0] for call in self.nice_mock.call_args_list],
            [0, DEFAULT_WORKER_NICE],
        )

    def test_pretranscribe_queue_caches_transcription_before_scan_enqueue(self):
        pre_queue = Queue()
        publisher = self.publisher(
            pretranscribeQueue=pre_queue,
            queue_poll_timeout=0.0,
        )
        publisher.transcriber = Mock()
        publisher.transcriber.transcribe.return_value = "coffee grounds"

        files = {}
        for field in (
            "colorImage",
            "depthImage",
            "heatmapImage",
            "topologyMap",
        ):
            path = self.data_dir / f"scan-pre-{field}"
            path.write_bytes(b"synthetic fixture")
            files[field] = str(path)

        waveform = make_synthetic_waveform()
        # Simulate MainController dispatching in-memory pre-transcription before the 6s sleep.
        pre_queue.put(("scan-pre", waveform, 16000))
        publisher.measure()
        self.assertEqual(publisher.transcriber.transcribe.call_count, 1)
        self.assertEqual(self.requests.uploads, [])

        # 6 seconds later, the full scan arrives with the same UID -> uploads immediately without re-transcribing.
        publisher.dataQueue.put(
            (
                "scan-pre",
                files,
                {"SoundController": {"data": {"TranscribedText": ""}}},
                None,
            )
        )
        publisher.measure()
        self.assertEqual(publisher.transcriber.transcribe.call_count, 1)
        self.assertEqual(len(self.requests.uploads), 1)
        self.assertEqual(
            self.requests.uploads[0][1]["SoundController"]["data"]["TranscribedText"],
            "coffee grounds",
        )

    def test_pretranscribe_error_falls_back_cleanly_to_in_memory_queue_retry(self):
        pre_queue = Queue()
        publisher = self.publisher(
            pretranscribeQueue=pre_queue,
            queue_poll_timeout=0.0,
        )
        publisher.transcriber = Mock()
        publisher.transcriber.transcribe.side_effect = [
            RuntimeError("transient"),
            "banana peel",
        ]

        files = self.enqueue(publisher, "scan-fallback", with_audio=False)
        # Clear dataQueue temporarily so pretranscribe runs first.
        queued_item = publisher.dataQueue.get_nowait()
        pre_queue.put(("scan-fallback", make_synthetic_waveform(), 16000))
        with self.assertLogs(level="WARNING"):
            publisher.measure()
        self.assertIn("scan-fallback", publisher._pending_audio)

        publisher.dataQueue.put(queued_item)
        publisher.measure()
        self.assertEqual(publisher.transcriber.transcribe.call_count, 2)
        self.assertNotIn("scan-fallback", publisher._pending_audio)
        self.assertEqual(len(self.requests.uploads), 1)
        self.assertEqual(
            self.requests.uploads[0][1]["SoundController"]["data"]["TranscribedText"],
            "banana peel",
        )

    def test_silent_scan_without_audio_skips_transcriber_and_uploads_empty_text(self):
        publisher = self.publisher(queue_poll_timeout=0.0)
        publisher.transcriber = Mock()
        files = self.enqueue(publisher, "scan-silent", with_audio=False)

        publisher.measure()
        publisher.transcriber.transcribe.assert_not_called()
        self.assertEqual(len(self.requests.uploads), 1)
        self.assertEqual(
            self.requests.uploads[0][1]["SoundController"]["data"]["TranscribedText"],
            "",
        )
        self.assertTrue(all(not Path(p).exists() for p in files.values()))

    def test_initialize_sweeps_persisted_legacy_wav_files_only(self):
        legacy_1 = self.data_dir / "downsampledAudio_2026-01-01--00-00-00.wav"
        legacy_2 = self.data_dir / "voiceRecording_2026-01-01--00-00-01.wav"
        keep_image = self.data_dir / "colorImage_2026-01-01--00-00-00.jpg"
        keep_config = self.data_dir / "config.json"
        for p in (legacy_1, legacy_2, keep_image, keep_config):
            p.write_bytes(b"synthetic")

        publisher = self.publisher(queue_poll_timeout=0.0)
        with patch("drivers.sensors.AsyncPublisher.AudioTranscriber"):
            publisher.initialize()

        self.assertFalse(legacy_1.exists())
        self.assertFalse(legacy_2.exists())
        self.assertTrue(keep_image.exists())
        self.assertTrue(keep_config.exists())

    def test_legacy_queued_row_purges_voice_recording_without_uploading(self):
        publisher = self.publisher(queue_poll_timeout=0.0)
        queue = publisher._ensure_queue()
        files = {}
        for field in ("colorImage", "depthImage", "heatmapImage", "topologyMap"):
            p = self.data_dir / f"legacy-{field}.jpg"
            p.write_bytes(b"synthetic")
            files[field] = str(p)
        legacy_wav = self.data_dir / "downsampledAudio_2026-01-01--01-02-03.wav"
        legacy_wav.write_bytes(b"RIFFlegacy")
        files["voiceRecording"] = str(legacy_wav)

        with queue._conn:
            queue._conn.execute(
                "INSERT INTO scans (uid, files_json, payload_json, transcription, dead_letter, created_at) "
                "VALUES (?, ?, ?, ?, 0, ?)",
                (
                    "legacy-row",
                    json.dumps(files),
                    json.dumps({"SoundController": {"data": {"TranscribedText": ""}}}),
                    "old speech text",
                    1.0,
                ),
            )

        publisher.transcriber = Mock()
        publisher.measure()

        self.assertFalse(legacy_wav.exists())
        self.assertEqual(len(self.requests.uploads), 1)
        uploaded_files, uploaded_data = self.requests.uploads[0]
        self.assertNotIn("voiceRecording", uploaded_files)
        self.assertEqual(
            set(uploaded_files.keys()),
            {"colorImage", "depthImage", "heatmapImage", "topologyMap"},
        )
        self.assertEqual(
            uploaded_data["SoundController"]["data"]["TranscribedText"],
            "old speech text",
        )


class RequestHandlerStatusCodeAndPayloadTests(unittest.TestCase):
    def _build_files(self, directory: Path) -> dict[str, str]:
        file_names = {}
        for field in (
            "colorImage",
            "depthImage",
            "heatmapImage",
            "topologyMap",
        ):
            ext = "ply" if field == "topologyMap" else "jpg"
            p = directory / f"{field}.{ext}"
            p.write_bytes(b"synthetic")
            file_names[field] = str(p)
        return file_names

    def test_preserves_non_json_http_status_code(self):
        captured = {}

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
                captured["payload"] = json.loads(data["data"])
                captured["file_names"] = [
                    os.path.basename(handle.name) for _, handle in files or []
                ]
                return FakeNonJsonResponse()

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            file_names = self._build_files(tmp_path)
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
                "SoundController": {"data": {"TranscribedText": "apple peel"}},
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
        self.assertEqual(captured["payload"]["transcription"], "apple peel")
        self.assertEqual(captured["payload"]["total_weight"], 1.0)
        self.assertNotIn("userTrigger", captured["payload"])
        self.assertNotIn("voiceRecording", captured["payload"])
        self.assertEqual(len(captured["file_names"]), 4)
        self.assertFalse(any(name.endswith(".wav") for name in captured["file_names"]))


if __name__ == "__main__":
    unittest.main()
