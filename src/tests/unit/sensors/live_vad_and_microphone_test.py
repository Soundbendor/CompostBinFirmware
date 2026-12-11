"""Unit tests for LiveVadEndpointDetector, Microphone, SoundController, and Speaker."""

from __future__ import annotations

from multiprocessing import Event, Queue
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock, patch
import wave

import numpy as np
import pytest

from drivers.sensors.Microphone import DEFAULT_FRAMES_PER_BUFFER, MAX_ALSA_CARDS, Microphone
from drivers.sensors.SoundController import SoundController
from drivers.sensors.Speaker import Speaker
from helpers.audio_dsp import TARGET_SAMPLE_RATE
from helpers.live_vad import LiveVadEndpointDetector, SILERO_HOP_SAMPLES


class FakeSileroSession:
    """Fake ONNX Runtime session returning a deterministic schedule of speech probabilities."""

    def __init__(self, probs: list[float]):
        self.probs = list(probs)
        self.calls: list[dict] = []

    def run(self, output_names, feeds):
        assert output_names == ["output", "stateN"]
        assert feeds["input"].shape == (1, 64 + SILERO_HOP_SAMPLES)
        assert feeds["state"].shape == (2, 1, 128)
        assert int(feeds["sr"][0]) == TARGET_SAMPLE_RATE
        self.calls.append(feeds)
        prob = self.probs.pop(0) if self.probs else 0.0
        return (
            np.array([[prob]], dtype=np.float32),
            np.ones((2, 1, 128), dtype=np.float32),
        )


def test_live_vad_stops_early_on_no_speech_timeout():
    # 2.5s / 0.032s = 78.125 -> 79 frames = 2.528s
    session = FakeSileroSession([0.05] * 100)
    detector = LiveVadEndpointDetector(
        session,
        no_speech_timeout_s=2.5,
        post_speech_silence_s=0.8,
        max_duration_s=8.0,
    )
    chunk = np.zeros(DEFAULT_FRAMES_PER_BUFFER, dtype=np.float32)
    reason = None
    for _ in range(50):
        reason = detector.process_chunk(chunk)
        if reason is not None:
            break
    assert reason == "no_speech_timeout"
    assert not detector.speech_detected
    assert 2.5 <= detector.elapsed_seconds < 2.6


def test_live_vad_ignores_brief_click_and_endpoints_after_speech():
    # 2 frames of click (< min_speech_frames=4), 5 frames silence,
    # 10 frames speech (320 ms), then 30 frames silence (> 800 ms -> stops at 25 frames).
    probs = [0.9, 0.9] + [0.05] * 5 + [0.85] * 10 + [0.05] * 30
    session = FakeSileroSession(probs)
    detector = LiveVadEndpointDetector(
        session,
        min_speech_frames=4,
        no_speech_timeout_s=2.5,
        post_speech_silence_s=0.8,
        max_duration_s=8.0,
    )
    chunk = np.zeros(DEFAULT_FRAMES_PER_BUFFER, dtype=np.float32)
    reason = None
    for _ in range(40):
        reason = detector.process_chunk(chunk)
        if reason is not None:
            break
    assert reason == "end_of_speech"
    assert detector.speech_detected
    assert detector.trailing_silence_seconds >= 0.8

    # reset() clears state for the next utterance
    detector.reset()
    assert not detector.speech_detected
    assert detector.elapsed_samples == 0
    assert detector.stop_reason is None


def test_live_vad_caps_continuous_speech_at_max_duration():
    session = FakeSileroSession([0.95] * 300)
    detector = LiveVadEndpointDetector(
        session,
        no_speech_timeout_s=2.5,
        post_speech_silence_s=0.8,
        max_duration_s=8.0,
    )
    chunk = np.zeros(DEFAULT_FRAMES_PER_BUFFER, dtype=np.float32)
    reason = None
    for _ in range(150):
        reason = detector.process_chunk(chunk)
        if reason is not None:
            break
    assert reason == "max_duration"
    assert detector.elapsed_seconds == pytest.approx(8.0, abs=0.05)


class FakeStream:
    def __init__(self, channels: int = 1, frames_per_buffer: int = DEFAULT_FRAMES_PER_BUFFER):
        self.channels = channels
        self.frames_per_buffer = frames_per_buffer
        self.started = False
        self.stopped = False
        self.closed = False
        self.reads = 0

    def start_stream(self):
        self.started = True

    def read(self, count, exception_on_overflow=False):
        self.reads += 1
        return b"\x00\x00" * (count * self.channels)

    def stop_stream(self):
        self.stopped = True

    def close(self):
        self.closed = True


class FakePyAudio:
    def __init__(self, *, devices=None, reject_mono=False, reject_all=False):
        self.devices = devices or [
            {"index": 0, "name": "vc4-hdmi-0", "maxInputChannels": 0},
            {"index": 1, "name": "USB PnP Sound Device: Audio", "maxInputChannels": 1},
        ]
        self.reject_mono = reject_mono
        self.reject_all = reject_all
        self.open_calls: list[dict] = []
        self.terminated = False

    def get_device_count(self):
        return len(self.devices)

    def get_device_info_by_index(self, idx):
        return self.devices[idx]

    def get_default_input_device_info(self):
        return self.devices[-1]

    def get_sample_size(self, fmt):
        return 2

    def open(self, **kwargs):
        self.open_calls.append(kwargs)
        if self.reject_all:
            raise OSError("Device unavailable")
        if self.reject_mono and kwargs.get("channels") == 1:
            raise OSError("Invalid number of channels")
        return FakeStream(
            channels=kwargs["channels"],
            frames_per_buffer=kwargs["frames_per_buffer"],
        )

    def terminate(self):
        self.terminated = True


def test_microphone_bounds_alsa_probing_and_selects_usb_device(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "src").mkdir()
    (tmp_path / "data").mkdir()
    monkeypatch.chdir(tmp_path / "src")

    amixer_mock = Mock(side_effect=subprocess.CalledProcessError(1, "amixer"))
    fake_pa = FakePyAudio()

    with (
        patch("drivers.sensors.Microphone.subprocess.check_call", amixer_mock),
        patch("drivers.sensors.Microphone.pyaudio.PyAudio", return_value=fake_pa),
        patch.dict(os.environ, {"AUDIO_LIVE_VAD": "0"}, clear=False),
    ):
        mic = Microphone(record_duration=0.2)
        assert amixer_mock.call_count == MAX_ALSA_CARDS
        mic.initialize()

        assert mic.device_index == 1
        assert mic.channels == 1
        assert mic.frames_per_buffer == DEFAULT_FRAMES_PER_BUFFER

        audio = mic.record()
        assert isinstance(audio, np.ndarray)
        assert audio.dtype == np.float32
        assert audio.size > 0
        # Zero speech .wav files may ever be written to disk.
        assert list((tmp_path / "data").glob("*.wav")) == []
        assert not hasattr(mic, "writeWave")


def test_microphone_falls_back_to_stereo_when_dac_rejects_mono(tmp_path, monkeypatch):
    (tmp_path / "src").mkdir()
    (tmp_path / "data").mkdir()
    monkeypatch.chdir(tmp_path / "src")

    fake_pa = FakePyAudio(reject_mono=True)
    with (
        patch("drivers.sensors.Microphone.subprocess.check_call"),
        patch("drivers.sensors.Microphone.pyaudio.PyAudio", return_value=fake_pa),
        patch.dict(os.environ, {"AUDIO_LIVE_VAD": "0"}, clear=False),
    ):
        mic = Microphone(record_duration=0.2)
        mic.initialize()
        audio = mic.record()

    assert [c["channels"] for c in fake_pa.open_calls] == [1, 2]
    assert mic.channels == 2
    assert isinstance(audio, np.ndarray)
    assert audio.ndim == 1
    assert audio.dtype == np.float32
    assert audio.size > 0
    assert list((tmp_path / "data").glob("*.wav")) == []


def test_microphone_returns_none_cleanly_when_open_fails(tmp_path, monkeypatch):
    (tmp_path / "src").mkdir()
    (tmp_path / "data").mkdir()
    monkeypatch.chdir(tmp_path / "src")

    fake_pa = FakePyAudio(reject_all=True)
    with (
        patch("drivers.sensors.Microphone.subprocess.check_call"),
        patch("drivers.sensors.Microphone.pyaudio.PyAudio", return_value=fake_pa),
        patch.dict(os.environ, {"AUDIO_LIVE_VAD": "0"}, clear=False),
    ):
        mic = Microphone(record_duration=0.2)
        mic.initialize()
        assert mic.record() is None
        assert mic.initialized is False


def test_microphone_live_vad_returns_empty_array_on_no_speech_timeout(tmp_path, monkeypatch):
    (tmp_path / "src").mkdir()
    (tmp_path / "data").mkdir()
    monkeypatch.chdir(tmp_path / "src")

    fake_pa = FakePyAudio()
    vad = LiveVadEndpointDetector(
        FakeSileroSession([0.0] * 20),
        no_speech_timeout_s=0.16,  # 5 hops = 160 ms (~3 PyAudio 1024-sample reads)
        max_duration_s=8.0,
    )
    with (
        patch("drivers.sensors.Microphone.subprocess.check_call"),
        patch("drivers.sensors.Microphone.pyaudio.PyAudio", return_value=fake_pa),
        patch(
            "drivers.sensors.Microphone.LiveVadEndpointDetector.from_model_dir",
            return_value=vad,
        ),
        patch.dict(os.environ, {"AUDIO_LIVE_VAD": "1"}, clear=False),
    ):
        mic = Microphone(record_duration=4.0)
        mic.initialize()
        audio = mic.record()

    assert isinstance(audio, np.ndarray)
    assert audio.dtype == np.float32
    assert audio.size == 0
    assert list((tmp_path / "data").glob("*.wav")) == []


def test_microphone_live_vad_returns_decoded_waveform_when_speech_detected(tmp_path, monkeypatch):
    (tmp_path / "src").mkdir()
    (tmp_path / "data").mkdir()
    monkeypatch.chdir(tmp_path / "src")

    fake_pa = FakePyAudio()
    # 6 frames speech (> min_speech_frames=4), then 8 frames silence (> 0.16s post-speech silence)
    vad = LiveVadEndpointDetector(
        FakeSileroSession([0.9] * 6 + [0.0] * 20),
        min_speech_frames=4,
        no_speech_timeout_s=2.5,
        post_speech_silence_s=0.16,
        max_duration_s=8.0,
    )
    with (
        patch("drivers.sensors.Microphone.subprocess.check_call"),
        patch("drivers.sensors.Microphone.pyaudio.PyAudio", return_value=fake_pa),
        patch(
            "drivers.sensors.Microphone.LiveVadEndpointDetector.from_model_dir",
            return_value=vad,
        ),
        patch.dict(os.environ, {"AUDIO_LIVE_VAD": "1"}, clear=False),
    ):
        mic = Microphone(record_duration=4.0)
        mic.initialize()
        audio = mic.record()

    assert isinstance(audio, np.ndarray)
    assert audio.dtype == np.float32
    assert 0 < audio.size < TARGET_SAMPLE_RATE
    assert list((tmp_path / "data").glob("*.wav")) == []


def _make_sound_controller(muted: bool):
    sound_queue = Queue()
    with patch("drivers.sensors.Microphone.subprocess.check_call"):
        sc = SoundController(sound_queue, muted=muted, record_duration=4)
    # Match DriverManager's [Event, callback] wrapping expected by SoundController.measure()
    sc.events = {name: [evt, None] for name, evt in sc.events.items()}
    return sc, sound_queue


def test_sound_controller_muted_suppresses_prompts_but_still_records():
    sc, sound_queue = _make_sound_controller(muted=True)
    assert sc.loopTime == 0.05

    captured = np.ones(1600, dtype=np.float32) * 0.1
    sc.playClip = Mock()
    sc.unmuteMic = Mock()
    sc.muteMic = Mock()
    sc.microphone.record = Mock(return_value=captured)

    sc.events["RECORD"][0].set()
    sc.measure()

    sc.playClip.assert_not_called()
    sc.unmuteMic.assert_called_once()
    sc.microphone.record.assert_called_once()
    sc.muteMic.assert_called_once()
    result = sound_queue.get(timeout=2.0)
    assert result["sample_rate"] == TARGET_SAMPLE_RATE
    assert np.array_equal(result["audio"], captured)
    assert not sc.events["RECORD"][0].is_set()


def test_sound_controller_unmuted_plays_prompts_and_handles_max_8s_array_without_blocking():
    sc, sound_queue = _make_sound_controller(muted=False)

    # 8-second 16 kHz float32 waveform (512 KB, exceeds default Linux Pipe SO_SNDBUF).
    full_utterance = np.linspace(-0.2, 0.2, TARGET_SAMPLE_RATE * 8, dtype=np.float32)
    sc.playClip = Mock()
    sc.unmuteMic = Mock()
    sc.muteMic = Mock()
    sc.microphone.record = Mock(return_value=full_utterance)

    sc.events["RECORD"][0].set()
    sc.measure()

    assert not sc.events["RECORD"][0].is_set()
    played = [call.args[0] for call in sc.playClip.call_args_list]
    assert played == ["../media/itemRequest.wav", "../media/startRecording.wav"]
    result = sound_queue.get(timeout=2.0)
    assert result["sample_rate"] == TARGET_SAMPLE_RATE
    assert np.array_equal(result["audio"], full_utterance)


def test_sound_controller_does_not_retry_on_silent_empty_array():
    sc, sound_queue = _make_sound_controller(muted=False)

    sc.playClip = Mock()
    sc.unmuteMic = Mock()
    sc.muteMic = Mock()
    sc.microphone.record = Mock(return_value=np.zeros(0, dtype=np.float32))

    sc.events["RECORD"][0].set()
    sc.measure()

    assert sc.microphone.record.call_count == 1
    result = sound_queue.get(timeout=2.0)
    assert isinstance(result["audio"], np.ndarray)
    assert result["audio"].size == 0
    assert not sc.events["RECORD"][0].is_set()


def test_sound_controller_sends_none_after_retry_exhaustion_to_prevent_deadlock():
    sc, sound_queue = _make_sound_controller(muted=True)

    sc.playClip = Mock()
    sc.unmuteMic = Mock()
    sc.muteMic = Mock()
    sc.microphone.record = Mock(return_value=None)

    sc.events["RECORD"][0].set()
    sc.measure()

    sc.playClip.assert_not_called()
    assert sc.microphone.record.call_count == 3
    result = sound_queue.get(timeout=2.0)
    assert result == {"audio": None, "sample_rate": TARGET_SAMPLE_RATE}
    assert not sc.events["RECORD"][0].is_set()


def test_speaker_play_clip_returns_cleanly_on_open_error(tmp_path):
    wav_path = tmp_path / "prompt.wav"
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 160)

    speaker = Speaker()
    speaker.pAudio = FakePyAudio(reject_all=True)
    speaker.initialized = True
    speaker.playClip(str(wav_path))
    assert speaker.initialized is False
