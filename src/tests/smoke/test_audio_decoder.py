"""Validate pure-NumPy in-memory PCM decoding and DSP preprocessing without downloading models."""

import unittest

import numpy as np

from helpers.audio_dsp import (
    TARGET_SAMPLE_RATE,
    decode_pcm16_bytes,
    preprocess_audio,
)


class AudioDecoderSmokeTests(unittest.TestCase):
    def test_decodes_and_preprocesses_synthetic_mono_and_stereo_pcm(self):
        mono_raw = b"\x00\x00" * TARGET_SAMPLE_RATE
        mono = decode_pcm16_bytes(mono_raw, channels=1)
        audio = preprocess_audio(mono, sample_rate=TARGET_SAMPLE_RATE)
        self.assertEqual(audio.shape, (TARGET_SAMPLE_RATE,))
        self.assertEqual(audio.dtype, np.float32)
        self.assertTrue(np.all(audio == 0))

        # Stereo recording with one dead channel preserves the active channel.
        t = np.arange(TARGET_SAMPLE_RATE, dtype=np.float32) / TARGET_SAMPLE_RATE
        tone = (0.2 * np.sin(2.0 * np.pi * 440.0 * t) * 32767.0).astype("<i2")
        stereo = np.column_stack([tone, np.zeros_like(tone)]).ravel()
        stereo_mono = decode_pcm16_bytes(stereo.tobytes(), channels=2)
        stereo_audio = preprocess_audio(stereo_mono, sample_rate=TARGET_SAMPLE_RATE)
        self.assertEqual(stereo_audio.shape, (TARGET_SAMPLE_RATE,))
        self.assertEqual(stereo_audio.dtype, np.float32)
        self.assertGreater(float(np.max(np.abs(stereo_audio))), 0.05)


if __name__ == "__main__":
    unittest.main()
