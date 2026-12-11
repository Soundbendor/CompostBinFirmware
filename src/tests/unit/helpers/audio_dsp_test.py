"""Unit tests for pure-NumPy in-memory PCM decoding and speech DSP."""

from __future__ import annotations

import numpy as np
import pytest

from helpers import audio_dsp
from helpers.audio_dsp import (
    TARGET_SAMPLE_RATE,
    decode_pcm16_bytes,
    highpass_filter,
    normalize_speech,
    preprocess_audio,
)


def test_decode_pcm16_mono_and_partial_frame_safety():
    raw = np.array([0, 16384, -16384], dtype="<i2").tobytes() + b"\x7f"
    decoded = decode_pcm16_bytes(raw, channels=1)
    assert decoded.dtype == np.float32
    assert decoded.shape == (3,)
    assert np.allclose(decoded, [0.0, 0.5, -0.5], atol=1e-4)
    assert decode_pcm16_bytes(b"", channels=1).size == 0


def test_decode_pcm16_stereo_selects_active_channel_without_6db_loss():
    t = np.arange(1600, dtype=np.float32) / TARGET_SAMPLE_RATE
    tone = 0.4 * np.sin(2.0 * np.pi * 440.0 * t)
    stereo = np.column_stack([tone, np.zeros_like(tone)]).ravel()
    raw = np.round(stereo * 32767.0).astype("<i2").tobytes()

    mono = decode_pcm16_bytes(raw, channels=2)
    assert mono.shape == (1600,)
    # Active channel peak stays near 0.4 instead of dropping to 0.2 (-6 dB).
    assert float(np.max(np.abs(mono))) > 0.38


def test_decode_pcm16_balanced_stereo_averages_channels():
    t = np.arange(1600, dtype=np.float32) / TARGET_SAMPLE_RATE
    left = 0.3 * np.sin(2.0 * np.pi * 440.0 * t)
    right = 0.3 * np.sin(2.0 * np.pi * 440.0 * t)
    raw = np.round(np.column_stack([left, right]).ravel() * 32767.0).astype("<i2").tobytes()

    mono = decode_pcm16_bytes(raw, channels=2)
    assert np.allclose(mono, left, atol=1e-3)


def test_highpass_attenuates_50hz_hum_and_dc_while_preserving_speech_band():
    t = np.arange(TARGET_SAMPLE_RATE, dtype=np.float32) / TARGET_SAMPLE_RATE
    hum_with_dc = 0.25 + 0.3 * np.sin(2.0 * np.pi * 50.0 * t)
    speech_tone = 0.3 * np.sin(2.0 * np.pi * 1000.0 * t)

    filtered_hum = highpass_filter(hum_with_dc, sample_rate=TARGET_SAMPLE_RATE, cutoff_hz=80.0)
    filtered_speech = highpass_filter(speech_tone, sample_rate=TARGET_SAMPLE_RATE, cutoff_hz=80.0)

    # DC offset removed
    assert abs(float(np.mean(filtered_hum))) < 1e-4
    # 50 Hz hum attenuated strongly (>8 dB -> RMS ratio < 0.40)
    hum_rms_in = float(np.sqrt(np.mean((0.3 * np.sin(2.0 * np.pi * 50.0 * t)) ** 2)))
    hum_rms_out = float(np.sqrt(np.mean(filtered_hum ** 2)))
    assert hum_rms_out / hum_rms_in < 0.40

    # 1 kHz speech preserved (>95% RMS retained)
    speech_rms_in = float(np.sqrt(np.mean(speech_tone ** 2)))
    speech_rms_out = float(np.sqrt(np.mean(filtered_speech ** 2)))
    assert speech_rms_out / speech_rms_in > 0.95


def test_normalize_speech_gates_silence_and_lifts_quiet_speech_without_clipping():
    quiet_noise = np.full(1600, 0.0005, dtype=np.float32)
    assert np.allclose(normalize_speech(quiet_noise), quiet_noise)

    t = np.arange(3200, dtype=np.float32) / TARGET_SAMPLE_RATE
    quiet_speech = 0.02 * np.sin(2.0 * np.pi * 600.0 * t)
    lifted = normalize_speech(quiet_speech, target_rms=0.08, max_gain_db=18.0)
    lifted_rms = float(np.sqrt(np.mean(lifted ** 2)))
    assert lifted_rms == pytest.approx(0.08, rel=0.05)
    assert float(np.max(np.abs(lifted))) <= 0.95 + 1e-5


def test_preprocess_audio_cleans_mono_and_stereo_arrays_in_memory():
    t = np.arange(TARGET_SAMPLE_RATE, dtype=np.float32) / float(TARGET_SAMPLE_RATE)
    signal = 0.25 + 0.04 * np.sin(2.0 * np.pi * 500.0 * t)
    processed = preprocess_audio(signal, sample_rate=TARGET_SAMPLE_RATE)
    assert processed.shape == (TARGET_SAMPLE_RATE,)
    assert processed.dtype == np.float32
    assert abs(float(np.mean(processed))) < 1e-3

    # 2D unbalanced stereo array selects active channel without -6 dB drop.
    stereo = np.column_stack([0.2 * np.sin(2.0 * np.pi * 500.0 * t), np.zeros_like(t)])
    stereo_out = preprocess_audio(stereo, sample_rate=TARGET_SAMPLE_RATE)
    assert stereo_out.shape == (TARGET_SAMPLE_RATE,)
    assert float(np.max(np.abs(stereo_out))) > 0.15


def test_preprocess_audio_handles_empty_and_rejects_invalid_sample_rate():
    empty = preprocess_audio(np.zeros(0, dtype=np.float32), sample_rate=TARGET_SAMPLE_RATE)
    assert empty.size == 0
    assert empty.dtype == np.float32

    with pytest.raises(ValueError, match="Invalid sample rate"):
        preprocess_audio(np.zeros(16, dtype=np.float32), sample_rate=0)

    # WAV file I/O helpers are removed so speech audio never touches disk.
    assert not hasattr(audio_dsp, "load_wav_pcm16")
    assert not hasattr(audio_dsp, "load_and_preprocess_wav")
