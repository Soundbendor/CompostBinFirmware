# `CompostBinFirmware` `asyncio` + `AnyIO` Migration Plan

This plan migrates the firmware from its 9-process `multiprocessing` polling loop ([DriverManager.py](../../src/drivers/DriverManager.py), [ThreadedDriver.py](../../src/drivers/ThreadedDriver.py)) to a single-process structured-concurrency architecture built on Python 3.14 `asyncio` and `anyio` (`4.13.0`, already locked in [uv.lock](../../uv.lock)).

> [!IMPORTANT]
> **Unchanged External & Persistent Contracts**
> - **Server HTTP contract ([scan-upload.md](../protocols/scan-upload.md)):** `POST /api/scan` multipart layout, field names, `token` header, and `colorImage_YYYY-MM-DD--HH-MM-SS.jpg` filename convention remain identical.
> - **Mobile BLE contract ([bluetooth.md](../protocols/bluetooth.md)):** GATT service/characteristic UUIDs (`31415924535897932384626433832790` + `2791..2794`, `ABC0`, `BEEF`) and JSON payloads remain identical.
> - **OpenBalena tags:** `BME688_CALIBRATED_STATE`, `BME688_IAQ_ACCURACY`, `RPI_SERIAL`, `REALSENSE_HEALTH`, and `REALSENSE_EXTRINSICS_BACKUP` key/value contracts remain identical.
> - **Bidirectional OTA compatibility (`cachedData.dat`):** For the initial release, offline queue snapshots continue serializing the legacy nested `data` schema alongside any new metadata so **both** forward OTA upgrades and emergency fleet rollbacks preserve unsent offline scans.

---

## 1. Target Runtime Architecture

```mermaid
flowchart TD
    Sig["SIGINT / SIGTERM Receiver"] --> TG["Root anyio.TaskGroup (Single Python 3.14 Process)"]

    TG --> Orch["ScanOrchestrator (MainController)"]
    TG --> Lid["LidSwitchService (gpiod Edge FD / loop.add_reader)"]
    TG --> BLE["BluetoothAndWiFiService (Native asyncio bluez-peripheral + async nmcli)"]
    TG --> BME["BME688Service (3.0s Deadline Poller + 24h Calibration Task)"]
    TG --> NAU["NAU7802Service (Paced Continuous Poller + Async Tare)"]
    TG --> LED["LEDService (Mode State + Camera Light Lock + Conditional 10Hz Spinner)"]
    TG --> Pub["AsyncPublisherService (MemoryObjectReceiveStream + httpx.AsyncClient)"]

    Lid -->|"SystemEvent Stream"| Orch
    BLE -->|"SystemEvent Stream"| Orch

    Orch -->|"await fail_after(15s) TaskGroup"| RS["RealsenseService.capture(scan_ts)"]
    Orch -->|"await fail_after(15s) TaskGroup"| MLX["MLX90640Service.capture(scan_ts)"]
    Orch -->|"await fail_after(15s) TaskGroup"| Snd["SoundService.record(scan_ts)"]
    Orch -->|"MemoryObjectSendStream[ScanJob]"| Pub

    BME -.->|"i2c_limiter + i2c_lock"| I2C["Shared /dev/i2c-1 Bus Lock"]
    NAU -.->|"i2c_limiter + i2c_lock"| I2C
    MLX -.->|"i2c_limiter + i2c_lock"| I2C

    Pub -->|"ProcessPoolExecutor(1) or whisper_limiter"| Whisper["AudioTranscriber (faster-whisper CTranslate2)"]
```

### Key Structural Changes
1. **Replace `Event` + `Pipe` RPCs with `async def` methods and `anyio.fail_after()`:** Capture peripherals (`RealsenseCam`, `MLX90640`, `SoundController`) stop running idle loops. `ScanOrchestrator` mints a single UTC `scan_ts`, acquires LED camera illumination via an async context manager, and runs all three captures concurrently inside an `anyio.create_task_group()` bounded by `anyio.fail_after(15.0)`.
2. **Isolate blocking hardware by bus with `anyio.CapacityLimiter` + `threading.Lock`:**
   - Every synchronous C/kernel call runs via `anyio.to_thread.run_sync(..., limiter=...)` so the `asyncio` event loop never blocks.
   - Dedicated single-slot limiters (`spi_limiter`, `realsense_limiter`, `audio_limiter`) ensure a wedged USB camera or ALSA device occupies at most 1 worker thread and cannot starve other subsystems.
   - All `/dev/i2c-1` devices (`BME688`, `NAU7802`, `MLX90640`) acquire one shared `threading.Lock` (`I2CBusLock`) inside their worker threads, eliminating multi-process I2C register corruption.
3. **Typed `anyio` memory streams for genuine asynchronous events:** Edge notifications (`LidClosed`, `LidOpened`, `WifiConnectivityChanged`, `MuteStateChanged`, `BluetoothStopped`) flow over `anyio.create_memory_object_stream(max_buffer_size=64)` (`MemoryObjectSendStream[SystemEvent]`) instead of 1,000 Hz `getEvent()` polling.
4. **Optional 1-worker `ProcessPoolExecutor` for `faster-whisper`:** While CTranslate2 releases the GIL during C++ `int8` inference, isolating [AudioTranscriber.py](../../src/drivers/sensors/AudioTranscriber.py) in a single-worker `ProcessPoolExecutor` (toggleable to a worker thread in workstation tests) keeps ~300 MB of model weights and multi-core OpenMP bursts completely decoupled from BSEC 3.0 s sensor timing and 10 Hz LED animations, while still reducing total Python processes from **10 down to 2** (or **1** in thread mode).

---

## 2. Sensor Polling Workflow & Performance Mapping

| Component | Current Multi-Process Workflow | Target `asyncio` + `AnyIO` Workflow | Performance & Timing Impact |
| --- | --- | --- | --- |
| **`BME688`** | Dedicated process; `sleep(1)` poll ([BME688.py](../../src/drivers/sensors/BME688.py#L83)) + internal 24h calibration thread + 2 [BalenaTagReporter.py](../../src/drivers/BalenaTagReporter.py) threads. | Long-lived task with monotonic deadline scheduling (`next_tick += 3.0` / `0.25s` pre-ready poll) calling `run_sync` under `i2c_lock`; calibration runs as a child task sharing the same BSEC read loop. | **Better BSEC accuracy:** hits BSEC LP `3.0 s ± 6.25%` (`±187.5 ms`) window instead of up to `1.0 s` overshoot; eliminates unlocked `/dev/i2c-1` collisions. |
| **`NAU7802`** | Dedicated process; averages 4×25 samples (~2.5 s) + `sleep(0.001)` ([NAU7802.py](../../src/drivers/sensors/NAU7802.py#L72-L97)), holding `/dev/i2c-1` continuously. | Long-lived task sampling chunks (e.g., 5–10 samples per `i2c_lock` acquisition at 40 SPS, `anyio.sleep(0.025)` between reads) into a rolling window + `async def tare()`. | **Same weight responsiveness, lower bus contention:** yields `i2c_lock` between ADC samples so `BME688` (3 s) and `MLX90640` (on-demand) never stall for 2.5 s. |
| **`LidSwitch`** | Dedicated process; 1,000 Hz `gpiod.get_value()` polling ([LidSwitch.py](../../src/drivers/sensors/LidSwitch.py#L53-L79)). | Kernel edge detection (`Edge.BOTH`, `100 ms` hardware debounce) registered via `loop.add_reader(request.fd, ...)` (with async poll fallback for test fakes). | **0% idle CPU & sub-ms latency** (down from 1,000 wakeups/sec). |
| **`LEDDriver`** | Dedicated process; 10 Hz `measure()` rewriting SPI every 100 ms even when LEDs are static/off ([LEDDriver.py](../../src/drivers/sensors/LEDDriver.py#L55-L93)). | Event-driven `set_mode()` + `asynccontextmanager` `camera_light()`; 10 Hz loop runs **only** during `LEDMode.PROCESSING` animation. | **0% idle SPI/CPU**; eliminates `CAMERA_READY` polling delay and prevents `AsyncPublisher` from clobbering white camera illumination mid-capture. |
| **`RealsenseCam`** | Dedicated process; 6.7 Hz idle poll waiting for `CAPTURE` ([RealsenseCamera.py](../../src/drivers/sensors/RealsenseCamera.py#L96)). | On-demand `async def capture(scan_ts)` executed via `run_sync` on `realsense_limiter(1)`. `librealsense2`, `numpy`, and `Pillow` release the GIL. | **Identical capture speed (~0.6–0.8 s)**, minus up to 350 ms of `loopTime` + `sleep(0.2)` barrier polling delay. |
| **`MLX90640`** | Dedicated process; 1,000 Hz idle poll waiting for `CAPTURE` ([MLX90640.py](../../src/drivers/sensors/MLX90640.py#L54-L71)). | On-demand `async def capture(scan_ts)` executed via `run_sync` under `i2c_lock` + `Pillow` encode outside `i2c_lock`. | **Faster & safer:** 0 idle wakeups/sec; releasing `i2c_lock` before bicubic resize keeps `/dev/i2c-1` hold time minimal. |
| **`SoundController`** | Dedicated process; 1,000 Hz idle poll checking 11 audio `Event`s ([SoundController.py](../../src/drivers/sensors/SoundController.py#L37-L201)). | On-demand `async def play_prompt(clip)` and `async def record(scan_ts)` serialized on `audio_limiter(1)` (`PyAudio` PortAudio C calls release the GIL). | **Identical 4.0 s parallel capture**, 0 idle wakeups/sec, and zero risk of muted-event deadlocks. |
| **`BluetoothDriver` & `WiFiManager`** | Dedicated process running `asyncio.run()` + blocking `subprocess.run(["nmcli", ...])` every 10 s ([NetworkDriver.py](../../src/drivers/NetworkDriver.py#L428-L485)). | Runs natively on the main `asyncio` loop; `nmcli`/`iwlist` use `await anyio.run_process(...)` with 15 s timeouts. | **More responsive BLE GATT:** Wi-Fi scans no longer freeze BLE characteristic reads/writes; credential updates via [DeviceKeyManager.py](../../src/drivers/DeviceKeyManager.py) are immediately visible in-process. |
| **`AsyncPublisher`** | Dedicated process; 1,000 Hz `dataQueue.empty()` poll + sync `httpx.Client` ([AsyncPublisher.py](../../src/drivers/sensors/AsyncPublisher.py#L80-L167)). | Awaits `MemoryObjectReceiveStream[ScanJob]`, transcribes via executor, uploads via `httpx.AsyncClient` with exponential backoff. | **0% idle CPU**, non-blocking network I/O, and ~200–350 MB lower container RAM across the consolidated runtime. |

---

## 3. Core Runtime Primitives to Introduce (`src/runtime/`)

Keep the new coordination layer under **~250 lines of standard Python + `AnyIO`** rather than building a new custom framework:

1. **`src/runtime/events.py` *(new)*:**
   - Typed `SystemEvent` union (`LidClosed`, `LidOpened`, `WifiConnectivityChanged`, `MuteStateChanged`, `BluetoothStopped`).
   - Frozen dataclasses `EnvironmentalReading`, `WeightReading`, `CaptureFiles`, and `ScanSnapshot` (with `.to_legacy_driver_manager_dict()` and `.from_legacy_driver_manager_dict()` for bidirectional `cachedData.dat` compatibility with [helpers/\_\_init\_\_.py](../../src/helpers/__init__.py#L269-L289)).
2. **`src/runtime/hardware.py` *(new)*:**
   - `HardwareExecutors`: owns `i2c_lock = threading.Lock()` plus named `anyio.CapacityLimiter(1)` instances (`i2c_read`, `spi_led`, `realsense`, `audio`) so hardware threads are strictly bounded.
   - `run_periodic(period_s, fn, *)`: monotonic deadline-compensated loop (`next_deadline = anyio.current_time() + period_s`) with cancellation propagation (`anyio.get_cancelled_exc_class()`).
3. **`src/runtime/offline_store.py` *(new)*:**
   - Atomic persistence (`tempfile.mkstemp` + `fsync` + `os.replace`) for `/firmware/data/cachedData.dat` that writes only on queue state transitions (eliminating the current 86,400 offline rewrites/day), commits server ACKs *before* deleting media files, and normalizes legacy `v0.2.0` cached entries on load.

---

## 4. Proposed `BalenaTagService` Async Refactoring

Today, [BalenaTagReporter.py](../../src/drivers/BalenaTagReporter.py) spans ~450 lines of lock/condition-variable state machinery and manages **5 separate on-demand worker threads and SDK clients across 3 processes** (`RPI_SERIAL` in [MainController.py](../../src/drivers/MainController.py#L414-L435), `BME688_CALIBRATED_STATE` + `BME688_IAQ_ACCURACY` in [BME688.py](../../src/drivers/sensors/BME688.py#L274-L281), and `REALSENSE_HEALTH` + `REALSENSE_EXTRINSICS_BACKUP` in [RealsenseCamera.py](../../src/drivers/sensors/RealsenseCamera.py#L314-L330)). Meanwhile, one-shot callers must either duplicate env/client wiring ([realsense_geometry.py](../../src/helpers/realsense_geometry.py#L893-L939)) or spawn a worker thread and busy-poll `acknowledged_state` ([realsense_diag.py](../../src/tools/realsense_diag.py#L276-L287)).

In the single-process `asyncio` + `AnyIO` runtime, this collapses into one long-lived `BalenaTagService` task owned by the root `anyio.TaskGroup`:

### Proposed API

```python
class BalenaTagService:
    # Non-blocking, fire-and-forget methods for sensor loops (never raise; coalesce latest value per key)
    def set(self, key: str, value: str) -> None: ...
    def clear(self, key: str) -> None: ...

    # Direct async methods for one-shot callers (realsense_diag.py, extrinsics recovery)
    async def publish_now(self, key: str, value: str) -> bool: ...
    async def read(self, key: str) -> str | None: ...

    # Long-lived background task run inside the root anyio.TaskGroup
    async def run(self) -> None: ...
```

### Complexity Eliminated

| Current Mechanism in `BalenaTagReporter` | Replacement in `BalenaTagService` |
| --- | --- |
| 5 per-tag on-demand threads + `threading.Condition` | 1 shared `anyio` task + `anyio.Event` wakeup; dict mutations between `await` points are atomic on the event loop. |
| Manual `close()`, `_stopping`, `worker.join(timeout)`, and `_sequence` / `_in_flight_state` tracking | Structured cancellation via the root `anyio.TaskGroup` (`SIGTERM` immediately cancels `anyio.sleep()` and in-flight HTTP calls); per-key desired vs. acknowledged dicts handle coalescing. |
| Duplicate client/retry state per tag across 3 processes | Single shared HTTP client and tag state table inside the consolidated process. |
| Busy-wait loop in [realsense_diag.py](../../src/tools/realsense_diag.py#L282-L285) and duplicate client setup in [realsense_geometry.py](../../src/helpers/realsense_geometry.py#L893-L939) | Direct `await tags.publish_now(...)` and `await tags.read(...)`. |

### Preserved Behavioral Invariants

- **Non-blocking, fault-isolated callers:** `set()` and `clear()` remain synchronous in-memory updates that never contact the network or raise into sensor tasks.
- **Convergence & deduplication:** Only the latest desired value per tag is retained; already-acknowledged values are skipped, and startup always republishes so drifted tags converge.
- **Resilient retries & secret safety:** Failed writes retry with capped exponential backoff (`5 s` doubling to `300 s`), logging only `type(error).__name__` and numeric HTTP status codes so `BALENA_API_KEY` never reaches logs.
- **Optional per-key minimum interval:** If still desired for `BME688_IAQ_ACCURACY` burn-in oscillation, a simple per-key monotonic timestamp check before writing preserves the 60 s coalesce window.
- **Graceful unconfigured mode:** Missing or malformed `BALENA_API_URL`, `BALENA_API_KEY`, or `BALENA_DEVICE_UUID` logs one warning at service startup and turns all methods into no-ops.

### Transport Options (`httpx.AsyncClient` vs. `balena-sdk`)

1. **Recommended — Direct `httpx.AsyncClient` against openBalena Pine REST:** `httpx>=0.28.1` is already locked in [pyproject.toml](../../pyproject.toml#L14) and used by `AsyncPublisher`. Resolving the numeric device ID once (`GET /v<N>/device?$filter=uuid eq '...'&$select=id`) and performing `device_tag` `GET`/`POST`/`PATCH`/`DELETE` with `httpx.Timeout(5.0)` eliminates `balena-sdk==17.3.0`, `_TimedRequestsProxy`, `_ensure_sdk_timeouts`, `"data_directory": False`, and all worker threads. *Prerequisite:* verify the deployed openBalena server's Pine API version (`v6` vs. `v7`) against an authorized device before cutover (per [ADR 0002](../adr/0002-bme688-calibration-device-tag.md#L62)).
2. **Fallback — Keep `balena-sdk==17.3.0` behind `anyio.to_thread.run_sync`:** Still simplifies the concurrency layer into one `BalenaTagService`, but requires retaining `_TimedRequestsProxy` because `anyio.fail_after(5.0)` cannot abort a blocked synchronous `requests` socket inside a worker thread.

### Staging Strategy

Leave the existing threaded `BalenaTagReporter` untouched during Phase 2 to isolate sensor-migration risk, then replace it with `BalenaTagService` in **Phase 3** alongside the `httpx.AsyncClient` migration for `RequestHandler` and `AsyncPublisher`. Record the architectural shift as an update/superseding note to [ADR 0002](../adr/0002-bme688-calibration-device-tag.md).

---

## 5. Phased Implementation Roadmap

> [!TIP]
> **Preserve Existing Hardware Fakes & Unit Tests**
> Keep hardware manipulation inside synchronous methods on each driver class (`initialize()`, `read_once()` / `capture_files(scan_ts)`, `close()`) and wrap them in thin async service adapters. That preserves the workstation hardware fakes in [bme688_test.py](../../src/tests/unit/sensors/bme688_test.py), [led_driver_test.py](../../src/tests/unit/sensors/led_driver_test.py), and [realsense_camera_test.py](../../src/tests/unit/sensors/realsense_camera_test.py) with minimal churn.

### Phase 0 — Pre-Flight Safety & Dependency Promotion
- Promote `anyio>=4.13.0` to a direct dependency in [pyproject.toml](../../pyproject.toml) (`uv lock --check` remains clean with zero new packages; `@pytest.mark.anyio` is already provided by `anyio.pytest_plugin`).
- Patch the vendored C-extension memory hazards in [bme68xmodule.c](../../bme68x-python-library-bsec2.6.1.0/bme68xmodule.c) (`4096 B` `work_buffer`, `bme_set_bsec_state` bounds check, stack heater-profile pointer lifetime per [firmware_code_review.md](firmware_code_review.md#L70-L76)) so running `BME688` inside the main process cannot trigger native heap/stack corruption.
- Add contract unit tests locking the exact `/api/scan` multipart JSON produced from both a fresh `ScanSnapshot` and a legacy `v0.2.0` `cachedData.dat` fixture.

### Phase 1 — Runtime Foundation (`src/runtime/`)
- Implement `src/runtime/events.py`, `src/runtime/hardware.py`, and `src/runtime/offline_store.py` with `@pytest.mark.anyio` unit tests covering deadline-compensated polling, `CapacityLimiter` isolation (proving a hung camera thread does not delay a 3.0 s poller), atomic `cachedData.dat` writes, and corrupt-cache quarantine.

### Phase 2 — Sensor & Peripheral Async Adapters
- **I2C Peripherals (`BME688`, `NAU7802`, `MLX90640`):**
  - Remove `multiprocessing.Value`/`Event` from driver constructors; accept `i2c_lock: threading.Lock` (defaulting to a local lock for standalone tests).
  - Refactor `NAU7802` to sample in short locked bursts (`5` samples per lock acquisition with `25 ms` async sleep between bursts) instead of holding I2C for 100 samples straight, and expose `async def tare()`.
  - Refactor `BME688` to run its 3.0 s LP measurement loop and 24-hour calibration state machine as one unified async task (eliminating the competing `calibration_thread` vs. `measure()` lock dance while keeping `BalenaTagReporter`).
  - Refactor `MLX90640` to expose `async def capture(scan_ts: float) -> CaptureFiles` (acquiring `i2c_lock` only during `mlx.getFrame()`, then releasing it before `Pillow` colormap/resize).
- **GPIO, SPI, USB Camera & Audio (`LidSwitch`, `LEDDriver`, `RealsenseCam`, `SoundController`):**
  - Upgrade `LidSwitch` to `gpiod` edge events (`loop.add_reader(request.fd, ...)`) pushing `LidOpened` / `LidClosed` onto the `SystemEvent` stream, with an injected async polling fallback for `FakeGPIO`.
  - Refactor `LEDDriver` into `LEDService` with `async def set_mode()`, `@asynccontextmanager async def camera_illumination()` (awaiting actual SPI render before yielding, and holding a priority lock until capture completes), and a background animation task active only in `LEDMode.PROCESSING`.
  - Refactor `RealsenseCam` to `async def capture(scan_ts: float) -> CaptureFiles` (accepting the shared `scan_ts` so all 5 scan files share an exact timestamp).
  - Refactor `SoundController` to `async def play_prompt(prompt: AudioPrompt)` (immediate no-op when `is_muted=True`, eliminating muted boot deadlocks) and `async def record(scan_ts: float) -> CaptureFiles` (always returning a typed result or raising `CaptureError`—never hanging a caller).

### Phase 3 — Native Async Networking & Publisher Pipeline
- **`WiFiManager` & `BluetoothDriver`:**
  - Replace blocking `subprocess.run` calls in [NetworkDriver.py](../../src/drivers/NetworkDriver.py) with `await anyio.run_process(..., check=False)` inside `anyio.fail_after(15.0)`.
  - Run `bluez-peripheral` `ServiceCollection` + `Advertisement` as a child task of the root `anyio.TaskGroup` (removing the nested `asyncio.run()`), emitting `WifiConnectivityChanged`, `MuteStateChanged`, and `BluetoothStopped` directly to the `SystemEvent` stream and updating shared credentials via `DeviceKeyManager`.
- **`RequestHandler`, `DeviceKeyManager`, & `AsyncPublisher`:**
  - Add async methods on `RequestHandler` using a long-lived `httpx.AsyncClient` and `contextlib.ExitStack` to close all 5 upload file descriptors deterministically.
  - Convert `AsyncPublisher` into an async consumer reading `ScanJob`s from a `MemoryObjectReceiveStream`, caching completed `faster-whisper` transcriptions in `OfflineScanStore` so upload retries never re-transcribe audio, and running `AudioTranscriber` inside a 1-worker `ProcessPoolExecutor` (or thread limiter).
- **`BalenaTagService` (replacing `BalenaTagReporter`):**
  - Replace the 5 per-tag [BalenaTagReporter.py](../../src/drivers/BalenaTagReporter.py) worker threads with one shared `BalenaTagService` task in the root `anyio.TaskGroup` (Section 4), migrating [realsense_geometry.py](../../src/helpers/realsense_geometry.py#L893-L939) to `await tags.read(...)` and [realsense_diag.py](../../src/tools/realsense_diag.py#L276-L287) to `await tags.publish_now(...)`.
  - Swap `balena-sdk==17.3.0` + `_TimedRequestsProxy` for `httpx.AsyncClient` once the deployed openBalena Pine API version is confirmed (or keep the SDK behind `anyio.to_thread.run_sync` as a fallback).

### Phase 4 — Orchestrator Cutover, Cleanup & Deployment Hardening
- Replace [MainController.py](../../src/drivers/MainController.py) and [main.py](../../src/main.py) with `anyio.run(run_firmware, backend="asyncio")` and `anyio.open_signal_receiver(signal.SIGINT, signal.SIGTERM)` for deterministic teardown (`LEDService` off, RealSense stopped, `ProcessPoolExecutor` shut down, `BalenaTagService` cancelled).
- Remove [DriverManager.py](../../src/drivers/DriverManager.py), [ThreadedDriver.py](../../src/drivers/ThreadedDriver.py), and [DriverBase.py](../../src/drivers/DriverBase.py) (alongside [driver_manager_test.py](../../src/tests/unit/drivers/driver_manager_test.py) and [threaded_driver_test.py](../../src/tests/unit/drivers/threaded_driver_test.py)), replacing [main_controller_capture_test.py](../../src/tests/unit/drivers/main_controller_capture_test.py) with full async orchestrator tests (lid-close happy path, RealSense timeout/abort cleanup, muted open-lid boot, concurrent upload + capture LED priority, `SIGTERM` shutdown).
- Update manual hardware scripts (`src/tests/*Test.py`) to run via `anyio.run(...)`.
- Update [docker-compose.yml](../../deploy/docker-compose.yml) to add `init: true`, `stop_grace_period: 30s`, and `PYTHONUNBUFFERED=1`.
- Update [architecture.md](../architecture.md) and record the decision in `docs/adr/0003-single-process-anyio-runtime.md`.

---

## 6. Verification & Hardware Acceptance Criteria

1. **Workstation Suite (`make check && make test`):**
   - All unit tests pass without hardware, DBus, GPIO, I2C, SPI, audio devices, or network access.
   - Dedicated `@pytest.mark.anyio` tests verify:
     - `collect_scan()` cancels/cleans up partial files cleanly when any single capture task exceeds `fail_after(15.0)` or raises an error.
     - Legacy `v0.2.0` `cachedData.dat` payloads load, transcribe, and upload identically after upgrade.
     - `SIGTERM` triggers clean task-group cancellation and calls every driver's `close()` hook within `< 2 s`.
2. **Raspberry Pi 5 Hardware-in-the-Loop Validation *(requires explicit user approval before running `make hw` or Livepush)*:**
   - **BSEC Timing Jitter:** During 10 consecutive lid-close scans with active RealSense `.ply` export and `faster-whisper` transcription, `BME688` polling intervals remain within `3.0 s ± 0.18 s` (99th percentile).
   - **I2C Bus Integrity:** Zero `OSError` / corrupt `0`/`-1` weight spikes on `/dev/i2c-1` across concurrent `NAU7802` + `BME688` + `MLX90640` reads.
   - **Resource Footprint:** Idle CPU drops near `0–2%` (from multi-process 1,000 Hz polling), container RSS drops by `> 200 MB`, and `balena stop` exits cleanly on `SIGTERM` before Docker's grace timeout.
3. **Rollback Path:**
   - Because `/firmware/data/{cachedData.dat,bme688_state.txt,api_credentials.json,config.json}` paths and formats remain backward-compatible, rolling a device back to the prior GHCR `sha-<commit>` image preserves calibration curves, credentials, and unsent offline scans.

---

## 7. Open Design Decisions Before Execution

1. **`AudioTranscriber` isolation:** Run `faster-whisper` in a **1-worker `ProcessPoolExecutor`** (isolates ~300 MB model weights and OpenMP CPU bursts from sensor/BLE timing; 2 processes total) vs. a **dedicated worker thread** (`CapacityLimiter(1)`; 1 process total).
2. **Phase 0 C-extension safety patch:** Include the buffer/pointer fixes in vendored [bme68xmodule.c](../../bme68x-python-library-bsec2.6.1.0/bme68xmodule.c) in Phase 0 before single-process cutover vs. keeping this refactor strictly Python-only first.
3. **Offline queue storage:** Keep atomic `cachedData.dat` JSON with the bidirectional `v0.2.0` compatibility adapter for this refactor vs. migrating directly to SQLite (`queue.db`) at the same time.
4. **OpenBalena tag transport (Section 4):** Replace `balena-sdk==17.3.0` with direct `httpx.AsyncClient` Pine REST calls (eliminates `_TimedRequestsProxy` and the SDK dependency once the fleet's openBalena Pine version is verified) vs. keeping `balena-sdk` wrapped in `anyio.to_thread.run_sync` with `_TimedRequestsProxy`.
