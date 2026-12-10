# Automatic Speech Recognition (ASR) Accuracy & Latency Improvement Plan

> [!NOTE]
> **Scope & Constraint:** Read-only audit and improvement plan for on-device speech transcription in the Smart Compost Bin firmware, strictly under the constraint that **all ASR inference runs locally and offline on a Raspberry Pi 5 with 8 GB RAM** (quad-core ARM Cortex-A76 @ 2.4 GHz, no NPU/GPU offload, no cloud ASR).

---

## 1. Executive Summary

The current firmware packages `openai/whisper-small.en` pre-quantized to CTranslate2 `int8` (~244 MiB on disk, ~650 MB RSS) inside the ARM64 container ([Dockerfile](../../Dockerfile#L8-L80)) and invokes it via `faster-whisper==1.2.1` in [AudioTranscriber.py](../../src/drivers/sensors/AudioTranscriber.py#L28-L43).

With **8 GB RAM** available, **memory is not the bottleneck**—more than 6 GB remains unused during scans. Real-world accuracy and latency are instead bottlenecked by four factors:

1. **Whisper’s fixed 30-second encoder padding:** CTranslate2 pads every 4-second compost clip to 30 seconds (`3000` mel frames / `1500` encoder positions), spending ~85% of CPU encoder compute on zero-padding.
2. **Conservative & unguarded `faster-whisper` settings:** `cpu_threads=2` leaves half the Pi 5 cores idle, `vad_filter=False` runs full inference on silent deposits (producing hallucinations), `beam_size=5` + 6-pass temperature fallback multiplies decoder latency, and there is no compost-domain vocabulary bias.
3. **Audio capture defects & rigid recording window:** `frames_per_buffer=128` (8 ms) drops frames during concurrent RealSense capture, `channels=2` risks a `-6 dB` SNR loss when downmixing a mono USB mic, and `record_duration=4` truncates multi-item descriptions while forcing short/silent deposits to wait 4 full seconds.
4. **Sequential pipeline scheduling:** [MainController.py](../../src/drivers/MainController.py#L303-L345) waits through a hardcoded `time.sleep(6)` load-cell debounce *after* audio capture finishes before queuing the recording to `AsyncPublisher`.

---

## 2. Current Audio & Transcription Pipeline Audit

Tracing a lid-close event end-to-end across the firmware:

| Stage | Location | Current Behavior | Accuracy / Latency Impact |
| :--- | :--- | :--- | :--- |
| **Prompt & Trigger** | [SoundController.py](../../src/drivers/sensors/SoundController.py#L174-L200) | Plays `itemRequest.wav` (1.84 s) + `startRecording.wav` (0.21 s). `startRecording.wav` plays even when `isMuted` is `True`. | 2.05 s pre-roll before mic opens; muted scans still record 4 s of ambient noise and queue ASR. |
| **Audio Capture** | [Microphone.py](../../src/drivers/sensors/Microphone.py#L27-L33), [L92-L129](../../src/drivers/sensors/Microphone.py#L92-L129) | Fixed `record_duration=4` s ([SoundController.py](../../src/drivers/sensors/SoundController.py#L26)), `16000 Hz`, `channels=2`, `frames_per_buffer=128` (8 ms), `exception_on_overflow=False`. | Silent buffer overflows during concurrent RealSense/MLX90640 capture; stereo downmix halves SNR if one channel is dead/floating; truncates speech >4 s. |
| **Load-Cell Debounce** | [MainController.py](../../src/drivers/MainController.py#L303-L345) | Receives `sound_files` at `L303`, then executes `time.sleep(6)` (`L339`) before calling `publisherQueue.put(...)` (`L345`). | Leaves 6.0 s of idle CPU time while the WAV is already on disk, delaying transcription start by 6 s. |
| **Model Loading** | [AsyncPublisher.py](../../src/drivers/sensors/AsyncPublisher.py#L183-L192), [AudioTranscriber.py](../../src/drivers/sensors/AudioTranscriber.py#L28-L34) | `WhisperModel(..., device="cpu", compute_type="int8", cpu_threads=2, local_files_only=True)` inside child process. | Defaults to 2/4 Cortex-A76 cores ([README.md](../../README.md#L51)); idle 1,000 Hz `sleep(0.001)` polling loops in other drivers ([DriverBase.py](../../src/drivers/DriverBase.py#L22), [SoundController.py](../../src/drivers/sensors/SoundController.py#L37)) add scheduling jitter. |
| **Decoding** | [AudioTranscriber.py](../../src/drivers/sensors/AudioTranscriber.py#L36-L43) | `model.transcribe(inputFile, language="en", beam_size=5)` (defaults: `vad_filter=False`, `temperature=[0.0..1.0]`, `without_timestamps=False`, `condition_on_previous_text=True`, `initial_prompt=None`). | Runs full 30 s encoder + 5-beam decoder on silent clips; 6× worst-case temperature retry spikes; silence hallucinations; homophone errors on food terms. |
| **Offline Assets Already Present** | [uv.lock](../../uv.lock#L599-L609), [uv.lock](../../uv.lock#L811-L815) | `faster-whisper==1.2.1` bundles `silero_vad_v6.onnx` locally; `onnxruntime==1.30.0` (with Python 3.14 `aarch64` wheels) is already locked and installed. | Silero VAD and ONNX Runtime inference work 100% offline with zero new runtime dependencies. |

---

## 3. Prioritized Improvement Plan

### Phase 1 — Zero-Dependency `AudioTranscriber` Tuning (Low Effort, Immediate Impact)

All changes in this phase are contained in [AudioTranscriber.py](../../src/drivers/sensors/AudioTranscriber.py), [AsyncPublisher.py](../../src/drivers/sensors/AsyncPublisher.py), and unit tests ([test_transcription.py](../../src/tests/unit/test_transcription.py)), requiring **no Dockerfile or dependency changes**.

1. **Enable offline Silero VAD (`vad_filter=True`):**
   - Uses the already-packaged `faster_whisper/assets/silero_vad_v6.onnx` via `onnxruntime` (zero downloads).
   - **Latency win:** Silent deposits return 0 speech chunks and bypass Whisper completely (**~20 ms vs. ~3–8 s**).
   - **Accuracy win:** Trims lid-closing thuds and kitchen ambient noise, eliminating silence hallucinations (*"Thank you."*, *"Thanks for watching."*, *"You"*).
   - Tune `vad_parameters` for short 4-second utterances instead of the 2-second podcast default:
     ```python
     vad_parameters={
         "min_silence_duration_ms": 400,
         "speech_pad_ms": 200,
         "min_speech_duration_ms": 150,
     }
     ```
2. **Add compost-domain vocabulary prompting (`initial_prompt` / `hotwords`):**
   - Pass a concise food-scrap glossary to bias decoding away from common homophone errors (*"coffee grounds"* → *"coughing rounds"*, *"eggshells"* → *"egg shelves"*, *"banana peel"* → *"bandanna pill"*):
     ```python
     initial_prompt=(
         "Compost bin food scraps: coffee grounds, eggshells, banana peel, "
         "apple core, avocado pit, vegetable scraps, fruit rinds, tea bag, "
         "paper towel, moldy bread, leftovers."
     )
     ```
   - **Guardrail:** Only use `initial_prompt` when `vad_filter=True` is enabled so empty/silent audio never reaches the decoder and echoes prompt tokens.
3. **Eliminate decoder waste and 6× fallback spikes:**
   - Reduce `beam_size=5` → **`beam_size=1` (greedy) or `2`** (2–3× faster decoder steps with minimal WER impact on 2–6 word item labels).
   - Set **`temperature=0.0`** (or `(0.0, 0.2)` with `best_of=2`) instead of `[0.0, 0.2, 0.4, 0.6, 0.8, 1.0]` to stop 6× worst-case latency spikes and high-temperature hallucinations on noisy clips.
   - Set **`without_timestamps=True`** (timestamps are discarded in [AudioTranscriber.py](../../src/drivers/sensors/AudioTranscriber.py#L41)), **`condition_on_previous_text=False`** (prevents repetition loops), and **`max_new_tokens=64`** (caps runaway decoding).
4. **Safely scale CPU threads (`WHISPER_CPU_THREADS` = `3` or `4` + `os.nice(10)`):**
   - Increase the default in [AudioTranscriber.py](../../src/drivers/sensors/AudioTranscriber.py#L32) from `2` to `3` (leaving one Cortex-A76 core dedicated to sensors), or `4` combined with `os.nice(10)` inside `AsyncPublisher.initialize()` ([AsyncPublisher.py](../../src/drivers/sensors/AsyncPublisher.py#L118)) so BSEC’s strict 3.0 s ± 187.5 ms loop ([BME688.py](../../src/drivers/sensors/BME688.py)) preempts OpenMP workers immediately.
   - Replace `sleep(0.001)` (1,000 Hz) busy-polling loops in idle workers ([DriverBase.py](../../src/drivers/DriverBase.py#L22), [SoundController.py](../../src/drivers/sensors/SoundController.py#L37)) with blocking `Event.wait()` or slower idle sleeps to eliminate context-switch stalls during CTranslate2 GEMMs.

---

### Phase 2 — Pipeline Latency Hiding & Audio Front-End Fixes (Medium Effort, Major Real-World Gains)

1. **Overlap transcription with the 6-second load-cell settling window (-6 s end-to-end latency):**
   - At [MainController.py](../../src/drivers/MainController.py#L303), `sound_files["voiceRecording"]` is already written to disk while [MainController.py](../../src/drivers/MainController.py#L339) sleeps `6` seconds for load-cell debounce.
   - Dispatching a pre-transcription request (or starting transcription asynchronously) immediately after `SoundController.RECORD` clears hides **up to 6 full seconds of ASR inference latency** beneath load-cell settling—meaning even a 3–4 s model finishes before the scan is queued for upload.
2. **Fix PyAudio overflow glitches and stereo SNR loss in [Microphone.py](../../src/drivers/sensors/Microphone.py):**
   - Increase `self.frames_per_buffer` from `128` (8 ms) to **`1024` or `2048` (64–128 ms)** ([Microphone.py](../../src/drivers/sensors/Microphone.py#L30)) so concurrent RealSense depth/PLY capture does not silently drop audio frames via `exception_on_overflow=False` ([Microphone.py](../../src/drivers/sensors/Microphone.py#L115)).
   - Switch from `channels = 2` ([Microphone.py](../../src/drivers/sensors/Microphone.py#L29)) to **mono (`channels = 1`)** (or detect/select the active channel in NumPy) to eliminate the `-6 dB` SNR penalty from downmixing a dead/floating second channel and halve uploaded WAV size.
   - Verify ALSA capture gain (`amixer` level, not only `cap`) and dynamic USB device discovery instead of hardcoded `device_index = 0` (which can enumerate as Pi 5 HDMI audio).
3. **In-memory DSP pre-filtering without mutating uploaded media:**
   - Pass a preprocessed `16 kHz` `np.float32` waveform directly into `model.transcribe(waveform, ...)` instead of a file path:
     - Skips PyAV/FFmpeg disk re-decoding overhead.
     - Applies DC-offset removal, an **80 Hz high-pass filter** (strips fridge/HVAC hum and lid thud), and gentle RMS/peak normalization (<2 ms in NumPy) **without altering the raw `voiceRecording` WAV uploaded to `/api/scan`**.
4. **Replace fixed 4-second capture with live Silero VAD endpointing:**
   - Replace `record_duration=4` ([SoundController.py](../../src/drivers/sensors/SoundController.py#L26)) with streaming Silero VAD over 32 ms mic chunks:
     - Abort after ~2.0–2.5 s if no speech starts (instant finish on silent deposits).
     - Stop ~600–800 ms after speech ends, with an 8–10 s maximum cap (prevents truncating multi-item food lists).
   - Gate `startRecording.wav` ([SoundController.py](../../src/drivers/sensors/SoundController.py#L185)) on `if not self.isMuted:` and skip unnecessary transcription when muted if voice prompting is suppressed.

---

### Phase 3 — Exploiting 8 GB RAM: Model & Engine Upgrades

Because 8 GB RAM easily accommodates 1–2 GB models, you have three strong upgrade paths depending on whether you prioritize **minimum latency + best accuracy**, **minimum engineering friction**, or **in-domain fine-tuning**:

| Candidate | Engine | Disk / RAM (`int8`) | Est. Pi 5 Latency (3–4 s clip, 4 threads) | English Accuracy vs. Current `small.en` | Engineering Effort |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Tuned `whisper-small.en` (Phase 1)** | `faster-whisper` | ~244 MiB / ~650 MB | ~1.2 – 2.2 s (~20 ms silence) | Better (VAD + domain prompt) | **Very Low** |
| **`distil-whisper/distil-medium.en`** | `faster-whisper` | ~400 MiB / ~850 MB | ~1.3 – 2.3 s | **Noticeably better** (24-layer encoder, 2-layer decoder) | **Very Low** (update `ARG`s in [Dockerfile](../../Dockerfile#L8-L9)) |
| **`distil-large-v3.5` / `whisper-large-v3-turbo`** | `faster-whisper` | ~760–810 MiB / ~1.5 GB | ~2.5 – 4.5 s *(hidden by 6 s load-cell wait)* | **Much better** (`large-v3`-class noise/accent robustness; `turbo` adds multilingual food names) | **Low** (update [Dockerfile](../../Dockerfile#L8-L9) + size assertion at [L76-L79](../../Dockerfile#L76-L79)) |
| **`NVIDIA Parakeet-TDT-0.6B-v2` (or `v3`)** | `sherpa-onnx` / `onnxruntime` | ~650 MiB / ~1.4 GB | **~0.3 – 0.7 s** | **Best** (outperforms `whisper-large-v3` on English WER) | **Medium** (swap backend inside `AudioTranscriber.py` + Stage 1 export) |
| **Moonshine (`moonshine-base`) / `whisper.cpp --audio-ctx`** | `onnxruntime` / `whisper.cpp` | ~120–250 MiB / ~400 MB | **~0.2 – 0.6 s** | Comparable to `base.en` / `small.en` | **Medium** (new inference wrapper or native C++ build) |
| **Fine-tuned `small.en` or `distil-medium.en`** | `faster-whisper` | ~244–400 MiB / ~700 MB | ~1.2 – 2.2 s (**0 ms extra cost**) | **+30–50% in-domain WER reduction** | **Medium** (offline GPU fine-tuning on uploaded `/api/scan` WAVs) |

#### Key Architectural Trade-Offs

1. **Best overall speed + accuracy on Pi 5 CPU — `NVIDIA Parakeet-TDT-0.6B-v2` (`int8` ONNX):**
   - Uses a FastConformer encoder (8× subsampling, **variable-length input—no 30-second padding tax**) paired with a Token-and-Duration Transducer (TDT) decoder that skips blank frames.
   - Fits comfortably in 8 GB RAM (~1.4 GB), transcribes 3–4 s utterances in **< 0.7 s**, and beats `whisper-large-v3` on English benchmarks.
   - *Packaging note:* `onnxruntime==1.30.0` already ships `cp314` `aarch64` wheels in [uv.lock](../../uv.lock#L811-L815); verify `sherpa-onnx` wheel availability for Python 3.14 `aarch64` or invoke the ONNX graph directly via `onnxruntime` + `numpy`.
2. **Lowest-effort major accuracy upgrade — `distil-large-v3.5` or `whisper-large-v3-turbo` (`int8` CTranslate2):**
   - [Dockerfile](../../Dockerfile#L60-L64) already runs `TransformersConverter(..., quantization="int8")` on `$BUILDPLATFORM`. Switching `WHISPER_SOURCE_REPO` / `WHISPER_SOURCE_REVISION` ([Dockerfile](../../Dockerfile#L8-L9)) and updating the `model_size` sanity check ([Dockerfile](../../Dockerfile#L76-L79)) upgrades directly to a 32-layer `large-v3` encoder with a fast 2- or 4-layer decoder.
   - Paired with Phase 2’s 6-second load-cell overlap, the ~3–4 s inference time adds **zero user-visible delay**. `whisper-large-v3-turbo` also handles non-English food names (*bok choy, jalapeño, kimchi, plantains*) and multilingual households.
3. **Highest accuracy-per-millisecond lever — Domain fine-tuning on existing bin recordings:**
   - Because `/api/scan` already collects `voiceRecording` WAVs ([scan-upload.md](../../docs/protocols/scan-upload.md#L19)), LoRA/full fine-tuning `whisper-small.en` or `distil-medium.en` offline on **2–10 hours** of real bin audio adapts to the exact USB mic, bin acoustics, kitchen noise profile, and food vocabulary with **0 ms runtime penalty**. Drop the fine-tuned checkpoint into [Dockerfile](../../Dockerfile#L8-L9) with zero runtime code changes.

---

## 4. Contract, Persistent-Data & Rollback Impact

| Area | Phase 1 | Phase 2 | Phase 3 |
| :--- | :--- | :--- | :--- |
| **Server contract (`POST /api/scan`)** | Unchanged (`transcription: str`, `voiceRecording` WAV) | Unchanged (keep WAV format compatible; DSP runs on in-memory `float32` copy; verify server accepts mono WAV before changing `channels=2` on disk) | Unchanged (`transcription: str` contract preserved) |
| **Persistent volume (`/firmware/data`)** | Unchanged | Unchanged (smaller WAV files if mono) | Unchanged (model lives in `/firmware/models/` inside the image, outside `/firmware/data`) |
| **Container image (`Dockerfile`)** | Unchanged | Unchanged (unless adding audio deps, not required with `numpy` + bundled Silero VAD) | Image size increases by ~150–560 MiB depending on chosen model; rebuild base image before `Dockerfile.dev` Livepush |
| **Hardware / Sensors** | Verify BME688 BSEC 3 s timing under `WHISPER_CPU_THREADS=3/4` | Requires Pi 5 + USB mic hardware test (`frames_per_buffer`, mono channel check, VAD endpointing) | Requires Pi 5 thermal, RAM RSS, and latency benchmark under active sensor load |
| **Rollback** | Revert code / redeploy previous image digest | Revert code / redeploy previous image digest | Redeploy previous pinned image digest; `cachedData.dat` schema is unchanged |

---

## 5. Verification & Benchmarking Checklist

Before promoting any phase to fleet devices:

1. **Workstation checks (no Pi hardware required):**
   - Update and run `make check` and `make test` (extending [test_transcription.py](../../src/tests/unit/test_transcription.py) for `vad_filter`, `initial_prompt`, `beam_size`, `temperature`, `max_new_tokens`, silence short-circuiting, and env-var validation).
   - Keep native/model imports mockable and offline-only (`local_files_only=True`, no Hub downloads).
2. **Offline ARM64 container smoke test:**
   - Build via `make image` and verify cold model load + synthetic speech/silence transcription with networking disabled (`--network none`).
3. **Pi 5 hardware benchmark (authorized test device, active sensors running):**
   - Build a small synthetic/consented evaluation set covering: (a) clean 1–3 word food items, (b) 5–8 second multi-item descriptions, (c) distant/noisy kitchen speech, and (d) pure silence / lid-close thud.
   - Measure per-phase:
     - **WER / entity accuracy** on food items and **hallucination rate** on silence clips;
     - **Median & p95 ASR latency** and **end-to-end lid-close → upload-ready latency**;
     - **Peak RSS** and **CPU temperature / throttling** (`vcgencmd get_throttled`) across 10 back-to-back scans;
     - **BME688 BSEC loop jitter** (confirming `next_call` stays within ±187.5 ms during concurrent transcription).
