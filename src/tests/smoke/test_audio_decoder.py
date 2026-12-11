"""Validate pure-NumPy WAV decoding and DSP preprocessing without downloading models."""

from pathlib import Path
import tempfile
import unittest
import wave

import numpy as np

from helpers.audio_dsp import TARGET_SAMPLE_RATE, load_and_preprocess_wav


class AudioDecoderSmokeTests(unittest.TestCase):
    def test_decodes_synthetic_mono_and_stereo_pcm_wavs(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            mono_path = Path(tmpdir) / "mono_silence.wav"
            with wave.open(str(mono_path), "wb") as recording:
                recording.setnchannels(1)
                recording.setsampwidth(2)
                recording.setframerate(TARGET_SAMPLE_RATE)
                recording.writeframes(b"\x00\x00" * TARGET_SAMPLE_RATE)

            audio, rate = load_and_preprocess_wav(mono_path)
            self.assertEqual(rate, TARGET_SAMPLE_RATE)
            self.assertEqual(audio.shape, (TARGET_SAMPLE_RATE,))
            self.assertEqual(audio.dtype, np.float32)
            self.assertTrue(np.all(audio == 0))

            # Stereo recording with one dead channel preserves the active channel.
            t = np.arange(TARGET_SAMPLE_RATE, dtype=np.float32) / TARGET_SAMPLE_RATE
            tone = (0.2 * np.sin(2.0 * np.pi * 440.0 * t) * 32767.0).astype("<i2")
            stereo = np.column_stack([tone, np.zeros_like(tone)]).ravel()
            stereo_path = Path(tmpdir) / "stereo_one_dead.wav"
            with wave.open(str(stereo_path), "wb") as recording:
                recording.setnchannels(2)
                recording.setsampwidth(2)
                recording.setframerate(TARGET_SAMPLE_RATE)
                recording.writeframes(stereo.tobytes())

            stereo_audio, stereo_rate = load_and_preprocess_wav(stereo_path)
            self.assertEqual(stereo_rate, TARGET_SAMPLE_RATE)
            self.assertEqual(stereo_audio.shape, (TARGET_SAMPLE_RATE,))
            self.assertEqual(stereo_audio.dtype, np.float32)
            self.assertGreater(float(np.max(np.abs(stereo_audio))), 0.05)


if __name__ == "__main__":
    unittest.main()
