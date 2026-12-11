"""
Will Richards, Oregon State University, 2024

Handles asynchronous audio transcription and scan upload delivery using the
durable SQLite-backed OfflineScanQueue.
"""

from __future__ import annotations

from collections import OrderedDict
import logging
import os
import random
from multiprocessing import Queue
from queue import Empty
from time import monotonic, sleep
from typing import Callable

from drivers.DriverBase import DriverBase
from drivers.sensors.AudioTranscriber import AudioTranscriber
from helpers import RequestHandler
from helpers.scan_queue import (
    BackoffConfig,
    DEFAULT_DB_PATH,
    OfflineScanQueue,
    ScanRecord,
    classify_upload_failure,
    missing_media_files,
)

DEFAULT_QUEUE_POLL_TIMEOUT_SECONDS = 1.0
DEFAULT_PRETRANSCRIBE_POLL_SECONDS = 0.1
DEFAULT_PRETRANSCRIBE_CACHE_SIZE = 8
DEFAULT_MAX_TRANSCRIPTION_ATTEMPTS = 5
DEFAULT_WORKER_NICE = 10


class AsyncPublisher(DriverBase):
    """
    Create a new instance of the async publisher.

    :param dataQueue: A queue of tuples of (uid, fileNameDict, dataPacketDict, failedOnce)
    :param pretranscribeQueue: Optional queue of (uid, voiceRecordingPath) hints dispatched
        before load-cell settling so ASR overlaps the 6-second debounce window.
    """

    def __init__(
        self,
        dataQueue: Queue,
        *,
        pretranscribeQueue: Queue | None = None,
        db_path: str = DEFAULT_DB_PATH,
        queue_poll_timeout: float = DEFAULT_QUEUE_POLL_TIMEOUT_SECONDS,
        backoff: BackoffConfig | None = None,
        max_transcription_attempts: int | None = DEFAULT_MAX_TRANSCRIPTION_ATTEMPTS,
        clock: Callable[[], float] = monotonic,
        jitter_fn: Callable[[float, float], float] = random.uniform,
    ):
        super().__init__("AsyncPublisher")
        self.loopTime = 0.05
        self.requests = RequestHandler()
        # Native model and SQLite connections cannot be pickled across forkserver;
        # initialize both inside the child worker process.
        self.transcriber = None
        self.queue: OfflineScanQueue | None = None
        self.dataQueue = dataQueue
        self.pretranscribeQueue = pretranscribeQueue
        self._pretranscribed: OrderedDict[str, str] = OrderedDict()

        self.db_path = db_path
        self.queue_poll_timeout = max(0.0, float(queue_poll_timeout))
        self.backoff = backoff or BackoffConfig()
        self.max_transcription_attempts = max_transcription_attempts
        self._clock = clock
        self._jitter_fn = jitter_fn

        self.lastResponseCode = -255

    def _lower_worker_priority(self) -> None:
        """Yield CPU scheduling priority so BME688's strict BSEC loop preempts ASR."""
        nice_fn = getattr(os, "nice", None)
        if not callable(nice_fn):
            return
        try:
            current_nice = nice_fn(0)
            delta = DEFAULT_WORKER_NICE - current_nice
            if delta > 0:
                nice_fn(delta)
        except OSError as exc:
            logging.debug("Unable to lower AsyncPublisher CPU priority: %s", exc)

    def _ensure_queue(self) -> OfflineScanQueue:
        if self.queue is None:
            self.queue = OfflineScanQueue(
                self.db_path,
                backoff=self.backoff,
                clock=self._clock,
                jitter_fn=self._jitter_fn,
            )
        return self.queue

    def initialize(self):
        """Initialize the offline queue and local transcription model."""
        self._lower_worker_priority()
        self._ensure_queue()
        try:
            self._initialize_transcriber()
        except Exception:
            # Keep the worker alive; a later scan can retry model initialization.
            logging.exception("Unable to initialize the transcription model")

    def kill(self):
        if self.queue is not None:
            self.queue.close()
            self.queue = None

    def _initialize_transcriber(self):
        if self.transcriber is None:
            self.transcriber = AudioTranscriber()
        self.data[self.moduleName]["data"]["initialized"].value = 1

    def _cache_pretranscribed(self, uid: str, text: str) -> None:
        self._pretranscribed[uid] = text
        self._pretranscribed.move_to_end(uid)
        while len(self._pretranscribed) > DEFAULT_PRETRANSCRIBE_CACHE_SIZE:
            self._pretranscribed.popitem(last=False)

    def _drain_pretranscribe_queue(self) -> None:
        if self.pretranscribeQueue is None:
            return
        while True:
            try:
                uid, voice_path = self.pretranscribeQueue.get_nowait()
            except Empty:
                break
            if not uid or not voice_path or uid in self._pretranscribed:
                continue
            try:
                self._initialize_transcriber()
                text = self.transcriber.transcribe(voice_path)
            except Exception:
                # Best-effort prefetch; normal durable queue transcription handles retries.
                logging.warning(
                    "Pre-transcription failed for scan %s; will retry after enqueue.",
                    uid,
                    exc_info=True,
                )
                continue
            self._cache_pretranscribed(uid, text)

    def _enqueue_item(self, queue: OfflineScanQueue, item) -> None:
        uid, file_names, data, _failed_once = item
        queue.enqueue(uid, file_names, data)
        cached = self._pretranscribed.pop(uid, None)
        if cached is not None:
            queue.save_transcription(uid, cached)

    def _drain_queue(self, queue: OfflineScanQueue) -> None:
        while True:
            try:
                item = self.dataQueue.get_nowait()
            except Empty:
                break
            self._enqueue_item(queue, item)

    def _refresh_auth_if_blocked(self, queue: OfflineScanQueue) -> None:
        if not queue.has_auth_blocked():
            return
        update_creds = getattr(self.requests, "updateAPICreds", None)
        if callable(update_creds):
            update_creds()
        queue.unblock_if_key_changed(getattr(self.requests, "apiKey", None))

    def _flash_led(self, event_name: str) -> None:
        if (
            "LEDDriver" in self.data
            and self.data["LEDDriver"]["data"]["initialized"].value == 1
            and not self.data["LEDDriver"]["events"]["CAMERA"][0].is_set()
        ):
            self.data["LEDDriver"]["events"][event_name][0].set()
            sleep(2)
            self.data["LEDDriver"]["events"]["NONE"][0].set()

    def _transcribe_if_needed(
        self, queue: OfflineScanQueue, record: ScanRecord
    ) -> bool:
        if not record.needs_transcription:
            return True

        try:
            self._initialize_transcriber()
        except Exception:
            delay = queue.schedule_retry(record.uid)
            logging.exception(
                "Transcription model initialization failed for scan %s; retrying in %.1fs",
                record.uid,
                delay or 0.0,
            )
            return False

        try:
            text = self.transcriber.transcribe(record.files["voiceRecording"])
        except FileNotFoundError:
            logging.error(
                "Dead-lettering scan %s without deleting remaining media: missing voice recording.",
                record.uid,
            )
            queue.mark_dead_letter(record.uid)
            return False
        except Exception:
            delay = queue.schedule_retry(
                record.uid, max_attempts=self.max_transcription_attempts
            )
            if delay is None:
                logging.exception(
                    "Dead-lettering scan %s after repeated transcription failures.",
                    record.uid,
                )
            else:
                logging.exception(
                    "Transcription failed for scan %s; retrying in %.1fs",
                    record.uid,
                    delay,
                )
            return False

        queue.save_transcription(record.uid, text)
        record.transcription = text
        return True

    def _process_record(self, queue: OfflineScanQueue, record: ScanRecord) -> None:
        missing = missing_media_files(record.files)
        if missing:
            logging.error(
                "Dead-lettering scan %s without deleting remaining media: missing %s.",
                record.uid,
                ", ".join(missing),
            )
            queue.mark_dead_letter(record.uid)
            return

        if not self._transcribe_if_needed(queue, record):
            return

        try:
            ok, code, body = self.requests.sendAPIRequest(
                record.files, record.upload_data()
            )
        except FileNotFoundError:
            logging.error(
                "Dead-lettering scan %s without deleting remaining media: file vanished during upload.",
                record.uid,
            )
            queue.mark_dead_letter(record.uid)
            return

        if ok:
            queue.ack(record.uid)
            for path in record.files.values():
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
            self.lastResponseCode = code
            self._flash_led("DONE")
            return

        kind = classify_upload_failure(code, body)
        if kind == "terminal":
            logging.error(
                "Terminal upload failure for scan %s (HTTP %s); dead-lettering without deleting media.",
                record.uid,
                code,
            )
            queue.mark_dead_letter(record.uid)
        elif kind == "auth_blocked":
            delay = queue.schedule_auth_retry(
                record.uid, getattr(self.requests, "apiKey", None)
            )
            if code != self.lastResponseCode:
                logging.warning(
                    "Upload for scan %s blocked by auth (HTTP %s); backing off %.1fs.",
                    record.uid,
                    code,
                    delay,
                )
        else:
            delay = queue.schedule_retry(record.uid)
            if code != self.lastResponseCode:
                logging.warning(
                    "Retryable upload failure for scan %s (HTTP %s); retrying in %.1fs.",
                    record.uid,
                    code,
                    delay or 0.0,
                )

        self.lastResponseCode = code
        self._flash_led("ERROR")

    def measure(self) -> None:
        queue = self._ensure_queue()
        self._drain_pretranscribe_queue()
        self._drain_queue(queue)
        self._refresh_auth_if_blocked(queue)

        record = queue.next_due()
        if record is None:
            due_in = queue.seconds_until_next_due()
            wait = (
                self.queue_poll_timeout
                if due_in is None
                else min(self.queue_poll_timeout, due_in)
            )
            if self.pretranscribeQueue is not None:
                wait = min(wait, DEFAULT_PRETRANSCRIBE_POLL_SECONDS)
            try:
                item = (
                    self.dataQueue.get(timeout=wait)
                    if wait > 0
                    else self.dataQueue.get_nowait()
                )
            except Empty:
                item = None

            self._drain_pretranscribe_queue()
            if item is not None:
                self._enqueue_item(queue, item)
                self._drain_queue(queue)

            self._refresh_auth_if_blocked(queue)
            record = queue.next_due()
            if record is None:
                return

        self._process_record(queue, record)
