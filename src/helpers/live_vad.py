"""Streaming Silero VAD endpoint detector for live microphone capture.

Uses the packaged offline ``silero_vad.onnx`` model via ONNX Runtime (1 CPU thread)
to end silent deposits early (~2.5 s), stop shortly after speech finishes (~0.8 s),
and allow multi-item utterances up to 8.0 s without fixed 4-second truncation.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import numpy as np

from helpers.audio_dsp import TARGET_SAMPLE_RATE

DEFAULT_VAD_PATH = "/firmware/models/silero-vad"
SILERO_MODEL_FILENAME = "silero_vad.onnx"
SILERO_HOP_SAMPLES = 512  # 32 ms at 16 kHz
SILERO_CONTEXT_SAMPLES = 64
SILERO_STATE_SHAPE = (2, 1, 128)

DEFAULT_THRESHOLD = 0.5
DEFAULT_NEG_THRESHOLD = 0.35
DEFAULT_MIN_SPEECH_FRAMES = 4  # 128 ms active speech to ignore transient lid clicks
DEFAULT_NO_SPEECH_TIMEOUT_S = 2.5
DEFAULT_POST_SPEECH_SILENCE_S = 0.8
DEFAULT_MAX_DURATION_S = 8.0


def _resolve_vad_file(vad_path: str | Path | None = None) -> Path:
    base = Path(
        vad_path
        or (os.environ.get("VAD_MODEL_PATH") or "").strip()
        or DEFAULT_VAD_PATH
    )
    return base if base.is_file() else base / SILERO_MODEL_FILENAME


class LiveVadEndpointDetector:
    """Stateful streaming Silero VAD endpointing detector at 16 kHz."""

    def __init__(
        self,
        session: Any,
        *,
        sample_rate: int = TARGET_SAMPLE_RATE,
        threshold: float = DEFAULT_THRESHOLD,
        neg_threshold: float | None = None,
        min_speech_frames: int = DEFAULT_MIN_SPEECH_FRAMES,
        no_speech_timeout_s: float = DEFAULT_NO_SPEECH_TIMEOUT_S,
        post_speech_silence_s: float = DEFAULT_POST_SPEECH_SILENCE_S,
        max_duration_s: float = DEFAULT_MAX_DURATION_S,
    ):
        if sample_rate != TARGET_SAMPLE_RATE:
            raise ValueError(f"LiveVadEndpointDetector requires {TARGET_SAMPLE_RATE} Hz audio")
        self._session = session
        self.sample_rate = sample_rate
        self.threshold = float(threshold)
        self.neg_threshold = (
            float(neg_threshold)
            if neg_threshold is not None
            else max(0.0, self.threshold - 0.15)
        )
        self.min_speech_frames = max(1, int(min_speech_frames))
        self.no_speech_timeout_s = max(0.1, float(no_speech_timeout_s))
        self.post_speech_silence_s = max(0.1, float(post_speech_silence_s))
        self.max_duration_s = max(self.no_speech_timeout_s, float(max_duration_s))

        self._sr_tensor = np.array([self.sample_rate], dtype=np.int64)
        self.reset()

    @classmethod
    def from_model_dir(
        cls,
        vad_path: str | Path | None = None,
        **kwargs: Any,
    ) -> LiveVadEndpointDetector:
        """Load ``silero_vad.onnx`` strictly offline using 1 ONNX Runtime CPU thread."""
        model_file = _resolve_vad_file(vad_path)
        if not model_file.is_file():
            raise FileNotFoundError(f"Packaged Silero VAD file is missing: {model_file}")

        import onnxruntime as ort

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1
        opts.inter_op_num_threads = 1
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        session = ort.InferenceSession(
            str(model_file),
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )
        return cls(session, **kwargs)

    def reset(self) -> None:
        """Reset Silero recurrent state and endpointing counters for a new utterance."""
        self._state = np.zeros(SILERO_STATE_SHAPE, dtype=np.float32)
        self._context = np.zeros(SILERO_CONTEXT_SAMPLES, dtype=np.float32)
        self._residual = np.zeros(0, dtype=np.float32)

        self.elapsed_samples = 0
        self.speech_detected = False
        self._in_speech = False
        self._active_speech_frames = 0
        self.trailing_silence_samples = 0
        self.stop_reason: str | None = None

    @property
    def elapsed_seconds(self) -> float:
        return self.elapsed_samples / float(self.sample_rate)

    @property
    def trailing_silence_seconds(self) -> float:
        return self.trailing_silence_samples / float(self.sample_rate)

    def _infer_frame(self, hop: np.ndarray) -> float:
        window = np.concatenate([self._context, hop])[None, :].astype(
            np.float32, copy=False
        )
        self._context = hop[-SILERO_CONTEXT_SAMPLES:].copy()

        output, new_state = self._session.run(
            ["output", "stateN"],
            {
                "input": window,
                "state": self._state,
                "sr": self._sr_tensor,
            },
        )
        self._state = np.asarray(new_state, dtype=np.float32)
        return float(np.asarray(output).reshape(-1)[0])

    def _update_state(self, prob: float) -> str | None:
        self.elapsed_samples += SILERO_HOP_SAMPLES

        if self._in_speech:
            if prob < self.neg_threshold:
                self._in_speech = False
        elif prob >= self.threshold:
            self._in_speech = True

        if self._in_speech:
            self._active_speech_frames += 1
            self.trailing_silence_samples = 0
            if self._active_speech_frames >= self.min_speech_frames:
                self.speech_detected = True
        else:
            if not self.speech_detected:
                self._active_speech_frames = 0
            else:
                self.trailing_silence_samples += SILERO_HOP_SAMPLES

        if self.elapsed_seconds >= self.max_duration_s:
            self.stop_reason = "max_duration"
        elif (
            self.speech_detected
            and self.trailing_silence_seconds >= self.post_speech_silence_s
        ):
            self.stop_reason = "end_of_speech"
        elif (
            not self.speech_detected
            and self.elapsed_seconds >= self.no_speech_timeout_s
        ):
            self.stop_reason = "no_speech_timeout"

        return self.stop_reason

    def process_chunk(self, samples: np.ndarray) -> str | None:
        """Feed a mono 16 kHz ``float32`` chunk and return the stop reason if done."""
        if self.stop_reason is not None:
            return self.stop_reason

        audio = np.asarray(samples, dtype=np.float32).reshape(-1)
        if audio.size == 0:
            return None

        if self._residual.size:
            audio = np.concatenate([self._residual, audio])

        usable = (audio.size // SILERO_HOP_SAMPLES) * SILERO_HOP_SAMPLES
        self._residual = audio[usable:].copy()

        for offset in range(0, usable, SILERO_HOP_SAMPLES):
            hop = audio[offset : offset + SILERO_HOP_SAMPLES]
            prob = self._infer_frame(hop)
            reason = self._update_state(prob)
            if reason is not None:
                return reason

        return None
