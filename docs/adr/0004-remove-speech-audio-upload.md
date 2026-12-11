# 0004 — Remove user speech audio persistence and upload (pure in-memory ASR pipeline)

- Status: accepted
- Date: 2026-12-10
- Supersedes in part: [0003 — Migrate on-device ASR to NVIDIA Parakeet-TDT-0.6B-v3 and Silero VAD via ONNX Runtime](0003-parakeet-tdt-onnx-asr.md) (5-file `voiceRecording` upload constraint)

## Context and constraints

Uploading raw user speech `.wav` files to `CompostBinServer` and storing them on `/firmware/data` and TrueNAS ZFS storage creates unnecessary household privacy exposure. Downstream consumers (`smart-bin-app` and Streamlit) never play or download speech audio—they only display and edit the transcribed `transcription` text.

Constraints:

- On-device transcription (`Parakeet-TDT-0.6B-v3` + `Silero VAD`) must continue executing 100% locally and offline on Raspberry Pi 5 CPU at `nice +10` so `BME688`'s strict 3.0 s ± 187.5 ms BSEC loop is never starved.
- The 6-second load-cell debounce overlap for pre-transcription must be preserved.
- Deployed fleets and `CompostBinServer` do not update atomically; older 5-file firmware must continue working cleanly during rollout.
- Any persisted legacy speech `.wav` files already sitting on Raspberry Pi devices (`/firmware/data/downsampledAudio_*.wav` or `voiceRecording_*.wav`) should be removed automatically on upgrade without uploading them.

## Decision

1. **4-file scan upload contract:** Remove `voiceRecording` from `POST /api/scan` JSON payloads, multipart uploads, `OfflineScanQueue.REQUIRED_FILE_KEYS`, `scan_payload.json`, and `tools/validate_repository.py`. Only the four visual/spatial artifacts (`colorImage`, `depthImage`, `heatmapImage`, `topologyMap`) are written to `/firmware/data` and uploaded.
2. **Pure in-memory speech capture and DSP:**
   - Remove `writeWave()` and `.wav` file writing from `Microphone.py`; `_record()` returns `None` on stream/init error (triggering `SoundController` retry), an empty `float32` array on live-VAD `no_speech_timeout` (skipping IPC audio transfer, DSP, and offline ASR/VAD entirely), or a decoded mono `float32` array otherwise.
   - Remove `wave`, `load_wav_pcm16()`, and `load_and_preprocess_wav()` from `src/helpers/audio_dsp.py`, replacing them with in-memory `preprocess_audio(samples, sample_rate)`. Retain `decode_pcm16_bytes` (with unbalanced-stereo active-channel selection), `highpass_filter`, and `normalize_speech`.
   - Update `AudioTranscriber.transcribe(audio, sample_rate=16000)` to operate strictly on in-memory `np.ndarray` waveforms.
3. **Non-blocking IPC & bounded in-memory ASR retry:**
   - Replace `SoundController`'s `multiprocessing.Pipe` with a `multiprocessing.Queue` (`soundControllerQueue`) so 8-second `float32` captures (512 KB) never block on Linux's ~212 KB default Unix socket buffer before clearing `SoundController.RECORD`.
   - `MainController` dispatches `(uid, audio, sample_rate)` to `pretranscribeQueue` only when speech audio is non-empty, preserving the 6-second load-cell overlap.
   - `AsyncPublisher` persists pre-transcribed or silent scans into SQLite in a single write (`enqueue(..., transcription=...)`), retains failed clips in a bounded in-memory `_pending_audio` cache (max 8 entries ≈ ≤4 MiB) for transient retries, and degrades gracefully to `transcription = ""` if `max_transcription_attempts` is exhausted or the worker restarts—preserving visual, mass, and gas data without dead-lettering.
4. **Legacy device `.wav` cleanup:** On startup (`AsyncPublisher.initialize()`), delete any persisted `downsampledAudio_*.wav` / `voiceRecording_*.wav` files in the data directory (leaving `../media/*.wav` prompts and visual/spatial files untouched), and strip/unlink any legacy `voiceRecording` path on pre-upgrade `queue.db` rows before upload.

## Consequences

- **Privacy:** Zero user speech audio is ever written to Raspberry Pi flash storage, transmitted over the network, or accepted/served by `CompostBinServer`.
- **SD-card longevity & efficiency:** Eliminates `.wav` file writes/deletes, reduces per-scan SQLite transactions from 3 to 2, and short-circuits silent deposits before DSP/Parakeet inference.
- **Rare durability tradeoff:** A sudden power loss or worker crash in the narrow window while `transcription` is still `NULL` uploads the scan with `transcription = ""` after reboot; users can still add or edit the text in `smart-bin-app`.

## Rejected alternatives

- *Ephemeral temp `.wav` deleted after transcription:* Still writes speech audio to container storage (risking orphaned `.wav`s on crash/power loss) and keeps all WAV I/O complexity across `Microphone.py`, `audio_dsp.py`, and `AudioTranscriber.py`.
- *Moving `AudioTranscriber` into `SoundController`:* Creates a scheduling priority conflict between real-time PyAudio I/O (`nice 0`) and 3-thread ONNX inference (`nice +10`), loses load-cell debounce overlap, and runs ASR on aborted camera captures.

## Compatibility, rollout, and rollback

- **Deploy `CompostBinServer` first:** The updated server omits `voiceRecording` from `CompostScan` (Pydantic `extra="ignore"`), silently discards uploaded audio files from older 5-file firmware without writing them to disk, omits `voiceRecording` from `GET /api/get_image_info`, and blocks audio extensions on `GET /api/media/...` and `POST /api/get_images`.
- **Deploy `CompostBinFirmware` second:** Once the tolerant server is live, fleet devices can upgrade safely. Rolling out firmware before the server would trigger HTTP `422` terminal errors.
- **Rollback:** Rolling back firmware while the new server is running is safe (drain `queue.db` first so old firmware does not encounter 4-file rows). Rolling back the server requires rolling back firmware first.
