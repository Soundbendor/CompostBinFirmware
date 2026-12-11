"""
Will Richards, Oregon State University, 2024

Provides functionality to interface with a standard USB microphone using a USB Audio DAC and PyAudio.
"""

from __future__ import annotations

import logging
import os
import subprocess
import wave
from time import gmtime, strftime, time

import pyaudio

from helpers.audio_dsp import TARGET_SAMPLE_RATE, decode_pcm16_bytes
from helpers.live_vad import DEFAULT_MAX_DURATION_S, LiveVadEndpointDetector

MAX_ALSA_CARDS = 8
DEFAULT_FRAMES_PER_BUFFER = 1024  # 64 ms at 16 kHz (2 x 512-sample Silero VAD frames)
DEFAULT_AUDIO_CHANNELS = 1
_PREFERRED_USB_MIC_TOKENS = ("usb", "waveshare", "uac", "microphone", "mic")


def _resolve_audio_channels() -> int:
    raw = (os.environ.get("AUDIO_CHANNELS") or "").strip()
    if not raw:
        return DEFAULT_AUDIO_CHANNELS
    try:
        parsed = int(raw)
    except ValueError:
        logging.warning("Invalid AUDIO_CHANNELS=%r; defaulting to %d.", raw, DEFAULT_AUDIO_CHANNELS)
        return DEFAULT_AUDIO_CHANNELS
    if parsed not in (1, 2):
        logging.warning("Unsupported AUDIO_CHANNELS=%d; defaulting to %d.", parsed, DEFAULT_AUDIO_CHANNELS)
        return DEFAULT_AUDIO_CHANNELS
    return parsed


def _resolve_float_env(name: str, default: float, *, minimum: float = 0.1) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        parsed = float(raw)
    except ValueError:
        logging.warning("Invalid %s=%r; defaulting to %.2f.", name, raw, default)
        return default
    if parsed < minimum:
        logging.warning("%s=%.2f below %.2f; defaulting to %.2f.", name, parsed, minimum, default)
        return default
    return parsed


def _live_vad_enabled() -> bool:
    raw = (os.environ.get("AUDIO_LIVE_VAD") or "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


class Microphone:
    """
    Create a new instance of the microphone which will be used to collect item descriptions.

    :param record_duration: Fallback fixed recording duration in seconds if live VAD is unavailable.
    """

    def __init__(self, record_duration=4, model=None):
        del model  # Retained only for backwards-compatible signature.

        # Audio recording parameters
        self.sampling_rate = TARGET_SAMPLE_RATE
        self.device_index = 0
        self.channels = _resolve_audio_channels()
        self.frames_per_buffer = DEFAULT_FRAMES_PER_BUFFER
        self.format = pyaudio.paInt16
        self.record_duration = float(record_duration)
        self.max_record_duration = _resolve_float_env(
            "AUDIO_MAX_RECORD_SECONDS",
            max(self.record_duration, DEFAULT_MAX_DURATION_S),
            minimum=1.0,
        )
        self.alsaSoundCardNum = 0

        self.pAudio = None
        self.stream = None
        self.initialized = False
        self.live_vad: LiveVadEndpointDetector | None = None

        self._enable_alsa_capture()

    def _enable_alsa_capture(self) -> None:
        """Enable ALSA microphone capture with bounded card probing."""
        with open(os.devnull, "wb") as devnull:
            for card in range(MAX_ALSA_CARDS):
                try:
                    subprocess.check_call(
                        [
                            "/usr/bin/amixer",
                            "-c",
                            str(card),
                            "set",
                            "Mic",
                            "cap",
                        ],
                        stdout=devnull,
                        stderr=subprocess.STDOUT,
                    )
                    self.alsaSoundCardNum = card
                    return
                except subprocess.CalledProcessError:
                    continue
                except FileNotFoundError:
                    logging.warning("amixer not found; skipping ALSA Mic capture setup.")
                    return
                except KeyboardInterrupt:
                    return
        logging.warning(
            "No ALSA card (0..%d) exposed a 'Mic' capture control; using card %d.",
            MAX_ALSA_CARDS - 1,
            self.alsaSoundCardNum,
        )

    def _select_input_device(self) -> int:
        """Discover the USB audio input device instead of relying on hardcoded index 0."""
        env_index = (os.environ.get("AUDIO_INPUT_DEVICE_INDEX") or "").strip()
        if env_index:
            try:
                parsed = int(env_index)
                if parsed >= 0:
                    return parsed
            except ValueError:
                logging.warning("Invalid AUDIO_INPUT_DEVICE_INDEX=%r; auto-detecting.", env_index)

        if self.pAudio is None:
            return 0

        first_input: int | None = None
        try:
            count = self.pAudio.get_device_count()
        except Exception as exc:
            logging.warning("Unable to enumerate PyAudio devices: %s", exc)
            count = 0

        for idx in range(count):
            try:
                info = self.pAudio.get_device_info_by_index(idx)
            except Exception:
                continue
            if int(info.get("maxInputChannels", 0) or 0) <= 0:
                continue
            if first_input is None:
                first_input = idx
            name = str(info.get("name", "")).lower()
            if any(token in name for token in _PREFERRED_USB_MIC_TOKENS):
                logging.info("Selected USB input audio device %d: %s", idx, info.get("name"))
                return idx

        try:
            default_info = self.pAudio.get_default_input_device_info()
            default_idx = int(default_info["index"])
            logging.info(
                "Selected default PyAudio input device %d: %s",
                default_idx,
                default_info.get("name"),
            )
            return default_idx
        except Exception:
            pass

        if first_input is not None:
            return first_input
        return 0

    def _init_live_vad(self) -> None:
        if not _live_vad_enabled():
            self.live_vad = None
            return
        try:
            self.live_vad = LiveVadEndpointDetector.from_model_dir(
                max_duration_s=self.max_record_duration
            )
            logging.info(
                "Live Silero VAD endpointing enabled (no_speech=%.1fs, silence=%.1fs, max=%.1fs).",
                self.live_vad.no_speech_timeout_s,
                self.live_vad.post_speech_silence_s,
                self.live_vad.max_duration_s,
            )
        except Exception as exc:
            self.live_vad = None
            logging.warning(
                "Live Silero VAD unavailable (%s); falling back to fixed %.1fs capture.",
                exc,
                self.record_duration,
            )

    def initialize(self):
        """Initialize PyAudio, select the input device, and load optional live VAD."""
        self.pAudio = pyaudio.PyAudio()
        self.device_index = self._select_input_device()
        self._init_live_vad()
        self.initialized = True
        logging.info("Microphone initialized (device_index=%d, channels=%d)!", self.device_index, self.channels)

    def writeWave(self, data, outputFile, channels: int | None = None):
        """Write recorded PCM frames out to a .wav file."""
        if self.pAudio:
            ch = self.channels if channels is None else channels
            with wave.open(outputFile, "wb") as wf:
                wf.setnchannels(ch)
                wf.setsampwidth(self.pAudio.get_sample_size(self.format))
                wf.setframerate(self.sampling_rate)
                wf.writeframes(b"".join(data))

    def _open_input_stream(self):
        """Open PyAudio input stream in mono, falling back to stereo if the DAC requires it."""
        candidate_channels = [self.channels]
        if self.channels == 1:
            candidate_channels.append(2)

        last_exc: Exception | None = None
        for ch in candidate_channels:
            try:
                stream = self.pAudio.open(
                    format=self.format,
                    rate=self.sampling_rate,
                    input=True,
                    channels=ch,
                    input_device_index=self.device_index,
                    frames_per_buffer=self.frames_per_buffer,
                )
                if ch != self.channels:
                    logging.warning(
                        "Audio device %d rejected %d-channel capture; using %d channels.",
                        self.device_index,
                        self.channels,
                        ch,
                    )
                    self.channels = ch
                return stream, ch
            except Exception as exc:
                last_exc = exc

        logging.error("Failed to open audio input device %d: %s", self.device_index, last_exc)
        self.initialized = False
        return None, self.channels

    def _record(self, outputFile):
        if self.pAudio is None:
            logging.warning("Microphone PyAudio handle is not initialized.")
            return ""

        stream, active_channels = self._open_input_stream()
        if stream is None:
            return ""
        self.stream = stream

        frames = []
        stop_reason = "fixed_duration"
        if self.live_vad is not None:
            self.live_vad.reset()
            max_chunks = max(
                1,
                int(self.sampling_rate / self.frames_per_buffer * self.max_record_duration),
            )
        else:
            max_chunks = max(
                1,
                int(self.sampling_rate / self.frames_per_buffer * self.record_duration),
            )

        logging.info("RECORDING....")
        try:
            stream.start_stream()
            for _ in range(max_chunks):
                data = stream.read(self.frames_per_buffer, exception_on_overflow=False)
                frames.append(data)
                if self.live_vad is not None:
                    mono_chunk = decode_pcm16_bytes(data, channels=active_channels)
                    reason = self.live_vad.process_chunk(mono_chunk)
                    if reason is not None:
                        stop_reason = reason
                        break
        finally:
            try:
                stream.stop_stream()
            finally:
                stream.close()

        fileName = outputFile.split(".")
        currentTime = time()
        outputPath = strftime(
            f"../data/{fileName[0]}_%Y-%m-%d--%H-%M-%S.{fileName[1]}",
            gmtime(currentTime),
        )
        self.writeWave(frames, outputPath, channels=active_channels)
        recorded_s = (len(frames) * self.frames_per_buffer) / float(self.sampling_rate)
        logging.info(
            "STOPPED RECORDING (%.2fs, reason=%s, channels=%d)",
            recorded_s,
            stop_reason,
            active_channels,
        )
        return outputPath

    def record(self):
        """Record a clip from the microphone."""
        if self.initialized:
            return self._record("downsampledAudio.wav")
        logging.warning("Microphone not initialized!")
        return ""

    def kill(self):
        """Terminate PyAudio cleanly."""
        if self.pAudio:
            self.pAudio.terminate()
            self.pAudio = None
