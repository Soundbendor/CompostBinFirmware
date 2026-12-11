# 0003 — Migrate on-device ASR to NVIDIA Parakeet-TDT-0.6B-v3 and Silero VAD via ONNX Runtime

- Status: accepted
- Date: 2026-12-10

## Context and constraints

The firmware previously packaged `openai/whisper-small.en` quantized to CTranslate2 `int8` (~244 MiB) via `faster-whisper==1.2.1` and `av==17.0.1` (PyAV). On the Raspberry Pi 5 (quad-core Cortex-A76, 8 GB RAM, CPU-only, offline), that pipeline suffered from four bottlenecks:

1. Whisper pads every short 1–8 s compost utterance to a fixed 30-second encoder window, wasting ~85% of CPU compute on zero-padding (~3–8 s latency per clip).
2. Unfiltered `faster-whisper` decoding ran full inference on silent deposits (producing hallucinations) and suffered 6× temperature-fallback spikes under kitchen noise.
3. Rigid 4-second stereo capture with 128-sample (8 ms) PyAudio buffers risked frame drops during concurrent RealSense capture, `-6 dB` SNR loss when downmixing a mono USB mic, and truncated multi-item descriptions.
4. `MainController` waited through a 6-second load-cell debounce after audio capture finished before queuing transcription to `AsyncPublisher`.

Constraints that shaped the decision:

- All ASR inference must execute 100% locally and offline on Raspberry Pi 5 CPU with Python 3.14 ARM64 wheels.
- `POST /api/scan` JSON schema (`transcription: str`), 5-file multipart layout, and `/firmware/data/queue.db` persistence semantics must remain intact.
- Native ML imports must remain mockable for workstation tests without requiring ONNX Runtime or hardware devices.
- Transcription must not starve `BME688`'s strict 3.0 s ± 187.5 ms BSEC loop.

## Decision

1. **Model & runtime:** Replace `faster-whisper`, `ctranslate2`, `tokenizers`, `huggingface-hub`, and `av` (PyAV) in the runtime environment with pure-Python `onnx-asr==0.12.0` running on the already-locked `onnxruntime==1.30.0` (`cp314` `aarch64` wheel). Package pinned revisions of:
   - `istupakov/parakeet-tdt-0.6b-v3-onnx` (`int8`, CC-BY-4.0) at `/firmware/models/parakeet-tdt-0.6b-v3`;
   - `istupakov/silero-vad-onnx` (MIT) at `/firmware/models/silero-vad`.
2. **In-memory audio DSP (`src/helpers/audio_dsp.py`):** Decode WAVs using stdlib `wave` + `numpy`, select the active channel on unbalanced stereo recordings, remove DC offset, apply an 80 Hz zero-phase high-pass filter, and apply noise-floor-gated speech normalization strictly in memory without modifying raw `voiceRecording` files uploaded to `/api/scan`.
3. **Offline Silero VAD & CPU priority:** Attach Silero VAD to `AudioTranscriber` via `.with_vad(...)` so silent clips bypass Parakeet inference cleanly. Default `ASR_CPU_THREADS` to `3` (retaining `WHISPER_MODEL_PATH` / `WHISPER_CPU_THREADS` as deprecated fallbacks with safe validation) and lower `AsyncPublisher`'s scheduling priority via `os.nice(10)`.
4. **Pipeline overlap & idle-loop cleanup:** Dispatch a best-effort `(uid, voice_path)` pre-transcription hint on `pretranscribeQueue` immediately after camera/audio capture completes and *before* `MainController`'s 6-second load-cell debounce. `AsyncPublisher` caches results by `uid` in memory and persists them when the durable scan record arrives on `publisherQueue`. Raise idle driver polling from 1,000 Hz (`0.001` s) to 20 Hz (`0.05` s).
5. **Audio capture hardening (`Microphone.py`, `SoundController.py`, `src/helpers/live_vad.py`):** Increase `frames_per_buffer` to `1024` (64 ms), default to mono (`channels=1`, with automatic stereo fallback if a USB DAC rejects mono), bound ALSA card probing, discover USB input devices dynamically, gate all spoken prompts (including `startRecording.wav` and retry prompts) on `not isMuted` while keeping mic capture active when muted, and add live streaming Silero VAD endpointing (`no_speech_timeout=2.5s`, `post_speech_silence=0.8s`, `max_duration=8.0s`).

## Consequences

- **Latency & accuracy:** Parakeet-TDT-0.6B-v3 eliminates Whisper's 30 s padding tax (~0.3–0.7 s per clip on Pi 5 CPU, ~6.3% Open ASR WER, 25 European languages with punctuation/capitalization). Combined with 6-second load-cell overlap, ASR adds ~0 s of post-debounce upload delay.
- **No `initial_prompt` hotwords:** Greedy ONNX TDT decoding does not accept Whisper-style free-text domain prompts. If domain-specific vocabulary errors appear on field recordings, `Parakeet-TDT-0.6B-v2` (English-only) can be swapped via a one-line `Dockerfile` `ARG` change, or lightweight post-processing can be evaluated.
- **Runtime dependency reduction & image size:** Removing `faster-whisper`, `ctranslate2`, `av`, `tokenizers`, and `huggingface-hub` eliminates PyAV pins and structurally guarantees offline-only runtime behavior. Net ARM64 container image size increases by ~305 MiB due to the 600M `int8` encoder (~622 MiB).
- **Livepush base rebuild:** Because `Dockerfile.dev` inherits `.venv` and `/firmware/models/` from `FIRMWARE_BASE`, a base image rebuild is required before `Dockerfile.dev` Livepush uses the new runtime.

## Rejected alternatives

- *Tuned `whisper-small.en` / `distil-large-v3.5` / `whisper-large-v3-turbo`:* Retains Whisper's fixed 30-second encoder window, heavier thermal bursts per scan, and the `faster-whisper` + `av==17.0.1` dependency stack.
- *`sherpa-onnx`:* Adds a separate native C++ wheel matrix for Python 3.14 `aarch64` when `onnxruntime==1.30.0` is already locked and pure-Python `onnx-asr` runs directly on top of it.
- *`Moonshine v2 Medium` / `Canary-180M-Flash`:* Smaller images, but higher English WER (or narrower language support) than Parakeet-TDT-0.6B while 8 GB RAM on Pi 5 comfortably accommodates Parakeet's ~1.4 GB peak RSS.

## Compatibility, rollout, and rollback

- `POST /api/scan` JSON fields, 5-file layout, Bluetooth GATT contracts, and `/firmware/data/queue.db` schema are unchanged.
- `AudioTranscriber` decodes both mono and legacy 2-channel queued WAVs seamlessly across upgrades and rollbacks.
- Rollback restores the previous pinned image digest; queued scans and media in `/firmware/data` remain readable without migration.
