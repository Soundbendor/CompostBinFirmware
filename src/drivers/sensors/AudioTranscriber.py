"""Local, CPU-only transcription using NVIDIA Parakeet-TDT-0.6B-v3 and Silero VAD via onnx-asr."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from time import monotonic

import numpy as np

from helpers.audio_dsp import TARGET_SAMPLE_RATE, preprocess_audio

DEFAULT_MODEL_NAME = "nemo-parakeet-tdt-0.6b-v3"
DEFAULT_MODEL_PATH = "/firmware/models/parakeet-tdt-0.6b-v3"
DEFAULT_VAD_PATH = "/firmware/models/silero-vad"
DEFAULT_CPU_THREADS = 3

REQUIRED_MODEL_FILES = (
    "config.json",
    "vocab.txt",
    "encoder-model.int8.onnx",
    "decoder_joint-model.int8.onnx",
)
REQUIRED_VAD_FILES = ("silero_vad.onnx",)

# Tuned for 1-8 s compost item utterances while ensuring min_speech_duration_ms > 2 * speech_pad_ms
# so onnx-asr's BaseVad._merge_segments rejects tiny ambient noise blips.
DEFAULT_VAD_OPTIONS = {
    "threshold": 0.5,
    "min_speech_duration_ms": 200.0,
    "min_silence_duration_ms": 400.0,
    "speech_pad_ms": 60.0,
}


def _resolve_model_dir(model_path: str | None) -> Path:
    if model_path:
        return Path(model_path)
    asr_env = (os.environ.get("ASR_MODEL_PATH") or "").strip()
    if asr_env:
        return Path(asr_env)
    legacy_env = (os.environ.get("WHISPER_MODEL_PATH") or "").strip()
    if legacy_env:
        logging.warning(
            "WHISPER_MODEL_PATH is deprecated; use ASR_MODEL_PATH instead."
        )
        return Path(legacy_env)
    return Path(DEFAULT_MODEL_PATH)


def _resolve_vad_dir(vad_path: str | None) -> Path:
    if vad_path:
        return Path(vad_path)
    vad_env = (os.environ.get("VAD_MODEL_PATH") or "").strip()
    if vad_env:
        return Path(vad_env)
    return Path(DEFAULT_VAD_PATH)


def _resolve_cpu_threads() -> int:
    raw = (os.environ.get("ASR_CPU_THREADS") or "").strip()
    env_name = "ASR_CPU_THREADS"
    if not raw:
        legacy = (os.environ.get("WHISPER_CPU_THREADS") or "").strip()
        if legacy:
            logging.warning(
                "WHISPER_CPU_THREADS is deprecated; use ASR_CPU_THREADS instead."
            )
            raw = legacy
            env_name = "WHISPER_CPU_THREADS"
    if not raw:
        return DEFAULT_CPU_THREADS

    try:
        parsed = int(raw)
    except ValueError:
        logging.warning(
            "Invalid %s=%r; falling back to %d CPU threads.",
            env_name,
            raw,
            DEFAULT_CPU_THREADS,
        )
        return DEFAULT_CPU_THREADS

    if parsed <= 0:
        logging.warning(
            "Non-positive %s=%d; falling back to %d CPU threads.",
            env_name,
            parsed,
            DEFAULT_CPU_THREADS,
        )
        return DEFAULT_CPU_THREADS

    cpu_count = os.cpu_count()
    if cpu_count and parsed > cpu_count:
        logging.warning(
            "%s=%d exceeds available CPUs (%d); clamping to %d.",
            env_name,
            parsed,
            cpu_count,
            cpu_count,
        )
        return cpu_count
    return parsed


class AudioTranscriber:
    def __init__(
        self,
        model_path: str | None = None,
        vad_path: str | None = None,
        *,
        use_vad: bool = True,
    ):
        model_dir = _resolve_model_dir(model_path)
        if not model_dir.is_dir():
            raise FileNotFoundError(
                f"Packaged transcription model is missing: {model_dir}"
            )
        for filename in REQUIRED_MODEL_FILES:
            if not (model_dir / filename).is_file():
                raise FileNotFoundError(
                    f"Packaged transcription file is missing: {filename}"
                )

        vad_dir: Path | None = None
        if use_vad:
            vad_dir = _resolve_vad_dir(vad_path)
            if not vad_dir.is_dir():
                raise FileNotFoundError(
                    f"Packaged Silero VAD model is missing: {vad_dir}"
                )
            for filename in REQUIRED_VAD_FILES:
                if not (vad_dir / filename).is_file():
                    raise FileNotFoundError(
                        f"Packaged Silero VAD file is missing: {filename}"
                    )

        cpu_threads = _resolve_cpu_threads()

        # Import and load native ONNX sessions only in the publisher's child process.
        import onnx_asr
        import onnxruntime as ort

        asr_opts = ort.SessionOptions()
        asr_opts.intra_op_num_threads = cpu_threads
        asr_opts.inter_op_num_threads = 1
        asr_opts.graph_optimization_level = (
            ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        )

        base_model = onnx_asr.load_model(
            DEFAULT_MODEL_NAME,
            path=str(model_dir),
            quantization="int8",
            sess_options=asr_opts,
            providers=["CPUExecutionProvider"],
        )

        if use_vad and vad_dir is not None:
            vad_opts = ort.SessionOptions()
            vad_opts.intra_op_num_threads = 1
            vad_opts.inter_op_num_threads = 1
            vad_opts.graph_optimization_level = (
                ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            )
            vad = onnx_asr.load_vad(
                "silero",
                path=str(vad_dir),
                sess_options=vad_opts,
                providers=["CPUExecutionProvider"],
            )
            self.model = base_model.with_vad(vad, **DEFAULT_VAD_OPTIONS)
        else:
            self.model = base_model

        self.cpu_threads = cpu_threads
        self.use_vad = use_vad

    def transcribe(
        self,
        audio: np.ndarray,
        sample_rate: int = TARGET_SAMPLE_RATE,
    ) -> str:
        start_time = monotonic()
        waveform = preprocess_audio(audio, sample_rate=sample_rate)
        if waveform.size == 0:
            logging.info("Transcription skipped empty audio in %.2f seconds", monotonic() - start_time)
            return ""

        result = self.model.recognize(waveform, sample_rate=sample_rate)
        if isinstance(result, str):
            transcription = result.strip()
        else:
            # Inference happens while consuming segment iterators returned by .with_vad().
            # Let AsyncPublisher handle failures from both recognize() and iteration.
            parts = []
            for segment in result:
                text = segment.text if hasattr(segment, "text") else str(segment)
                cleaned = text.strip()
                if cleaned:
                    parts.append(cleaned)
            transcription = " ".join(parts)

        elapsed = monotonic() - start_time
        audio_seconds = waveform.size / float(sample_rate)
        rtf = elapsed / audio_seconds if audio_seconds > 0 else 0.0
        logging.info(
            "Transcription took %.2f seconds (%.2fs audio, RTF=%.2f)",
            elapsed,
            audio_seconds,
            rtf,
        )
        return transcription
