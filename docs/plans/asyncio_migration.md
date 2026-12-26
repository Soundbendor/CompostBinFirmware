# `CompostBinFirmware` `asyncio` + `AnyIO` Migration Plan

This plan migrates the firmware from its 9-process `multiprocessing` polling loop ([DriverManager.py](../../src/drivers/DriverManager.py), [ThreadedDriver.py](../../src/drivers/ThreadedDriver.py)) to a single-process structured-concurrency architecture built on Python 3.14 `asyncio` and `anyio` (`4.13.0`, already locked in [uv.lock](../../uv.lock)).

> [!IMPORTANT]
> **Unchanged External & Persistent Contracts**
> - **Server HTTP contract ([scan-upload.md](../protocols/scan-upload.md), [ADR 0004](../adr/0004-remove-speech-audio-upload.md)):** `POST /api/scan` 4-file multipart layout (`colorImage`, `depthImage`, `heatmapImage`, `topologyMap`), JSON metadata field names (including `transcription`), `token` header, and timestamped filename convention remain identical.
> - **Mobile BLE contract ([bluetooth.md](../protocols/bluetooth.md)):** GATT service/characteristic UUIDs (`31415924535897932384626433832790` + `2791..2794`, `ABC0`, `BEEF`) and JSON payloads remain identical.
> - **OpenBalena tags:** `BME688_CALIBRATED_STATE`, `BME688_IAQ_ACCURACY`, and `RPI_SERIAL` behavior remains identical.
> - **Persistent storage (`/firmware/data/`):** Reuse the existing SQLite WAL [OfflineScanQueue](../../src/helpers/scan_queue.py) (`/firmware/data/queue.db`), `/firmware/data/bme688_state.txt`, `/firmware/data/api_credentials.json`, and `/firmware/data/config.json` formats unchanged so **both** forward OTA upgrades and emergency fleet rollbacks preserve unsent offline scans, credentials, and calibration curves.

---

## 1. Target Runtime Architecture

```mermaid
flowchart TD
    Sig["SIGINT / SIGTERM Receiver"] --> TG["Root anyio.TaskGroup (Single Python 3.14 Process)"]

    TG --> Orch["ScanOrchestrator (MainController)"]
    TG --> Lid["LidSwitchService (gpiod Edge FD / loop.add_reader)"]
    TG --> BLE["BluetoothAndWiFiService (Native asyncio bluez-peripheral + async nmcli)"]
    TG --> BME["BME688Service (3.0s Deadline Poller + 24h Calibration Task)"]
    TG --> NAU["NAU7802Service (40 SPS Per-Sample Poller + Async Tare)"]
    TG --> LED["LEDService (Mode State + Camera Light Lock + Conditional 10Hz Spinner)"]
    TG --> Pub["AsyncPublisherService (MemoryObjectReceiveStream + OfflineScanQueue + httpx.AsyncClient)"]

    Lid -->|"SystemEvent Stream"| Orch
    BLE -->|"SystemEvent Stream"| Orch

    Orch -->|"await fail_after(15s) TaskGroup"| RS["RealsenseService.capture(scan_ts)"]
    Orch -->|"await fail_after(15s) TaskGroup"| MLX["MLX90640Service.capture(scan_ts)"]
    Orch -->|"await fail_after(15s) TaskGroup"| Snd["SoundService.record() (in-memory float32 + Silero VAD)"]
    Orch -->|"pretranscribe + ScanJob Streams"| Pub

    BME -.->|"per-transfer i2c_lock (unlocked during 140-320ms heater wait)"| I2C["Shared /dev/i2c-1 (I2C_RDWR + 400 kHz staged)"]
    NAU -.->|"per-sample i2c_lock (<0.5ms hold, 25ms async sleep)"| I2C
    MLX -.->|"per-transfer i2c_lock (yield on dataReady==0)"| I2C

    Pub -->|"ProcessPoolExecutor(1, nice +10) or asr_limiter"| ASR["AudioTranscriber (Parakeet-TDT-0.6B-v3 + Silero VAD ONNX)"]
```

### Key Structural Changes
1. **Replace `Event` + `Pipe` RPCs with `async def` methods and `anyio.fail_after()`:** Capture peripherals (`RealsenseCam`, `MLX90640`, `SoundController`) stop running idle loops. `ScanOrchestrator` mints a single UTC `scan_ts`, acquires LED camera illumination via an async context manager, and runs all three captures concurrently inside an `anyio.create_task_group()` bounded by `anyio.fail_after(15.0)`. In-memory speech audio continues to flow directly to pre-transcription during the 6-second load-cell settle window without touching disk ([ADR 0004](../adr/0004-remove-speech-audio-upload.md)).
2. **Isolate blocking hardware by bus with `anyio.CapacityLimiter` + per-transfer `i2c_lock`:**
   - Every synchronous C/kernel call runs via `anyio.to_thread.run_sync(..., limiter=...)` so the `asyncio` event loop never blocks.
   - Dedicated single-slot limiters (`spi_limiter`, `realsense_limiter`, `audio_limiter`) ensure a wedged USB camera or ALSA device occupies at most 1 worker thread and cannot starve other subsystems.
   - All `/dev/i2c-1` devices (`BME688`, `NAU7802`, `MLX90640`) share one in-process `threading.Lock` (or `anyio.CapacityLimiter(1)` for FIFO ordering) acquired **strictly per I2C wire transfer** (see [Section 2](#2-shared-devi2c-1-serialization-hold-time-discipline--gil-safety)).
3. **Typed `anyio` memory streams for genuine asynchronous events:** Edge notifications (`LidClosed`, `LidOpened`, `WifiConnectivityChanged`, `MuteStateChanged`, `BluetoothStopped`) flow over `anyio.create_memory_object_stream(max_buffer_size=64)` (`MemoryObjectSendStream[SystemEvent]`) instead of `getEvent()` polling.
4. **Optional 1-worker `ProcessPoolExecutor` (`nice +10`) for ONNX ASR:** While `onnxruntime` releases the GIL during C++ `int8` Parakeet-TDT-0.6B-v3 inference (`ASR_CPU_THREADS=3`, [ADR 0003](../adr/0003-parakeet-tdt-onnx-asr.md)), isolating [AudioTranscriber.py](../../src/drivers/sensors/AudioTranscriber.py) in a single low-priority worker process (toggleable to a worker thread in workstation tests) keeps ~650 MB of model weights and multi-core CPU bursts decoupled from BSEC 3.0 s sensor timing and 10 Hz LED animations, while still reducing total Python processes from **10 down to 2** (or **1** in thread mode).

---

## 2. Shared `/dev/i2c-1` Serialization, Hold-Time Discipline & GIL Safety

Consolidating `BME688`, `NAU7802`, and `MLX90640` into one process removes the need for cross-process `fcntl.flock` on `/tmp/i2c1.lock` ([firmware_code_review.md](firmware_code_review.md#L72-L75)), **but single-process concurrency does not automatically solve I2C contention or blocking**. Four invariants are mandatory to avoid starving BSEC (`3.0 s ± 187.5 ms`), corrupting load-cell weights, or freezing the `asyncio` event loop:

> [!CAUTION]
> **Critical C-Extension GIL Hazard (`bme68xmodule.c`):**
> [bme68xmodule.c](../../bme68x-python-library-bsec2.6.1.0/bme68xmodule.c) and [internal_functions.c](../../bme68x-python-library-bsec2.6.1.0/internal_functions.c) currently contain **zero `Py_BEGIN_ALLOW_THREADS` / `Py_END_ALLOW_THREADS` blocks**, and `bme_get_bsec_data()` calls `pi3g_delay_us()` (`nanosleep`) for **140–320 ms** every 3 seconds ([bme68xmodule.c](../../bme68x-python-library-bsec2.6.1.0/bme68xmodule.c#L1187-L1188)). In a single-process `asyncio` runtime, calling `get_bsec_data()` via `anyio.to_thread.run_sync()` without releasing the GIL will **freeze the entire event loop (BLE GATT, LidSwitch, 10 Hz LEDs, Audio, RealSense, AsyncPublisher) for 140–320 ms every 3 seconds**.

### Mandatory I2C & GIL Invariants

1. **`BME688` C-Extension (`bme68xmodule.c` + `internal_functions.c`) — GIL Release, Atomic `I2C_RDWR`, and Unlocked Heater Wait:**
   - **Release the Python GIL:** Wrap all blocking C I2C transfers (`bme68x_init`, `pi3g_set_conf`, `pi3g_set_heater_conf_*`, `bme68x_set_op_mode`, `bme68x_get_data`, `bsec_do_steps`) and `pi3g_delay_us()` (`nanosleep`) in `Py_BEGIN_ALLOW_THREADS` / `Py_END_ALLOW_THREADS` (strictly keeping all `PyObject*` / `PyDict` allocation and manipulation outside GIL-free blocks).
   - **Atomic `I2C_RDWR` transfers:** Replace `pi3g_read()`'s split `write(fd, &regAddr, 1)` + `read(fd, regData, len)` ([internal_functions.c](../../bme68x-python-library-bsec2.6.1.0/internal_functions.c#L34-L54)) with a single atomic `ioctl(fd, I2C_RDWR, &rdwr)` using two `struct i2c_msg` entries (proper repeated-START, no `read()` issued after a failed `write()`), and convert `pi3g_write()` to a single-message `ioctl(fd, I2C_RDWR, &rdwr)` carrying `i2c_addr` explicitly on `BMEObject`.
   - **Never hold `i2c_lock` across the 140–320 ms heater wait:** Split `bme_get_bsec_data()` into a non-sleeping trigger step and read step (recommended: `trigger_bsec_measurement()` returns `del_period_us` → release `i2c_lock` + `await anyio.sleep(del_period_us / 1e6)` → re-acquire `i2c_lock` + `finish_bsec_measurement()`), keeping each I2C lock hold to **`<1 ms`** and freeing the worker thread during the heater dwell. *(Fallback if keeping the monolithic `get_bsec_data()` Python API: guard `pi3g_read`/`pi3g_write` with a shared lock and never lock across `pi3g_delay_us()`.)*

2. **`MLX90640` — Per-Transfer Locking & Status-Poll Yield (Never Lock Across `mlx.getFrame()`):**
   - At `REFRESH_2_HZ`, `adafruit_mlx90640.MLX90640.getFrame()` takes **500–1,000+ ms** (waiting for two 500 ms subpages in a **zero-sleep, unbounded** `while dataReady == 0:` loop on register `0x8000`, reading two 1664-byte frames, and running pure-Python temperature math). Holding `i2c_lock` across `getFrame()` would starve `BME688` past its `±187.5 ms` jitter window on every lid-close scan.
   - Pass a thin `LockedI2C` wrapper around `busio.I2C` into `adafruit_mlx90640.MLX90640(locked_i2c)` that acquires `i2c_lock` **only for individual `writeto` / `readfrom_into` / `writeto_then_readfrom` wire transfers** (`<0.5 ms` for status/control words; `~37.5 ms` at 400 kHz or `~150 ms` at 100 kHz for each 1664-byte subpage read) and releases `i2c_lock` immediately between polls.
   - Throttle the zero-sleep `0x8000` status poll by yielding/sleeping `2–5 ms` (outside `i2c_lock`) whenever `dataReady == 0` and enforcing a bounded subpage wait timeout so a wedged thermal sensor cannot hang a worker thread. Perform `Pillow` colormap/bicubic resize completely outside `i2c_lock`.

3. **`NAU7802` — Per-Single-Sample Locking, 25 ms Async Pacing & Explicit Error Handling (Never Lock Across Multi-Sample Bursts):**
   - At `40 SPS`, even a 5–10 sample burst requires **125–250 ms** of ADC conversion time — holding `i2c_lock` across a multi-sample burst can still violate BSEC's `±187.5 ms` tolerance.
   - Wrap `smbus2.SMBus(1)` in a `LockedSMBus` proxy acquiring `i2c_lock` **only per single register/sample read (`<0.5 ms`)**, sleeping `await anyio.sleep(0.025)` **outside** `i2c_lock` between conversions into a rolling window (aligned with [load_cell_migration.md](load_cell_migration.md)).
   - Replace `PyNAU7802.getAverage()`/`getWeight()`'s silent `-1`/`0` error swallowing with explicit `OSError`/timeout handling so transient bus glitches never inject phantom weights.

4. **Staged balenaOS `400 kHz` I2C Clock Rollout (`dtparam=i2c_arm_baudrate=400000`):**
   - Blinka ignores the `frequency=400000` argument to `busio.I2C(...)` on Linux, leaving `/dev/i2c-1` at the 100 kHz kernel default (~150 ms wire hold per 1664-byte `MLX90640` subpage).
   - All software changes above are safe at **both 100 kHz and 400 kHz** (no atomic firmware + host-config deploy required).
   - Separately stage `dtparam=i2c_arm_baudrate=400000` (the NAU7802 hardware ceiling; MLX90640 supports 1 MHz and BME688 supports 3.4 MHz) via balenaOS `BALENA_HOST_CONFIG_dtparam` on **one test Pi 5 first** to verify Qwiic signal integrity, reducing `MLX90640`'s worst-case lock hold from **~150 ms → ~37.5 ms** before rolling out to the fleet.

### Worst-Case I2C Lock Hold Budget

| Sensor / Operation | Lock Hold Scope | Hold @ 100 kHz | Hold @ 400 kHz | Waiting Behavior |
| --- | --- | --- | --- | --- |
| **`BME688`** config / trigger / read | Single `I2C_RDWR` or config/read step | `< 2 ms` | `< 0.5 ms` | `140–320 ms` heater dwell runs **unlocked + GIL released** |
| **`NAU7802`** ready check + 24-bit read | Single sample (`1 + 3` bytes) | `< 1 ms` | `< 0.3 ms` | `25 ms` (40 SPS) `anyio.sleep` runs **unlocked** |
| **`MLX90640`** status poll (`0x8000`) | Single 2-byte `I2C_RDWR` | `< 0.5 ms` | `< 0.2 ms` | `2–5 ms` poll backoff runs **unlocked** |
| **`MLX90640`** subpage RAM read (`0x0400`) | Single 1664-byte `I2C_RDWR` | `~150 ms` | `~37.5 ms` | 500 ms inter-subpage wait & `Pillow` resize run **unlocked** |

Even at 100 kHz, worst-case single-transfer blocking stays under BSEC's `187.5 ms` budget; at 400 kHz, there is **~5× headroom** (`37.5 ms` vs. `187.5 ms`).

---

## 3. Sensor Polling Workflow & Performance Mapping

| Component | Current Multi-Process Workflow | Target `asyncio` + `AnyIO` Workflow | Performance & Timing Impact |
| --- | --- | --- | --- |
| **`BME688`** | Dedicated process; `0.1 s` poll ([BME688.py](../../src/drivers/sensors/BME688.py#L39)) + internal 24h calibration thread + 2 [BalenaTagReporter.py](../../src/drivers/BalenaTagReporter.py) threads; `bme68x` holds GIL during 140–320 ms heater `nanosleep` and uses split `write`/`read`. | Single unified async task (3.0 s LP loop + 24h calibration + 6h/shutdown atomic checkpoints) using GIL-releasing `I2C_RDWR` and split trigger → `await anyio.sleep(del_period)` → read under per-transfer `i2c_lock`. | **Consistent BSEC accuracy & zero event-loop stalls:** stays inside `3.0 s ± 187.5 ms` without freezing BLE/LEDs/LidSwitch; eliminates competing calibration thread. |
| **`NAU7802`** | Dedicated process; `loopTime = 0.05` ([DriverBase.py](../../src/drivers/DriverBase.py#L22)) calling 4×25 samples with `PyNAU7802`'s internal `1 ms` spin loop (~800–1000 I2C tx/s) ([NAU7802.py](../../src/drivers/sensors/NAU7802.py#L72-L97)). | Long-lived task reading **1 sample per `i2c_lock` acquisition (`<0.5 ms`)** with `await anyio.sleep(0.025)` outside the lock into a rolling window + `async def tare()` + explicit `OSError`/timeout checks. | **~20× lower I2C traffic, zero phantom spikes:** eliminates bus flooding and `PyNAU7802` silent `0`/`-1` corruption. |
| **`LidSwitch`** | Dedicated process; 20 Hz `gpiod.get_value()` polling ([LidSwitch.py](../../src/drivers/sensors/LidSwitch.py#L53-L79), no debounce/bias). | Kernel edge detection (`Edge.BOTH`, dynamic `pinctrl-rp1` discovery, `100 ms` hardware debounce) registered via `loop.add_reader(request.fd, ...)` (with async poll fallback for test fakes). | **0% idle CPU & sub-ms edge latency**; eliminates enum/initial-state race. |
| **`LEDDriver`** | Dedicated process; 10 Hz `measure()` rewriting SPI every 100 ms with `auto_write=True` + `.show()` ([LEDDriver.py](../../src/drivers/sensors/LEDDriver.py#L55-L93)). | Event-driven `set_mode()` (`auto_write=False`, dirty-only SPI writes) + `@asynccontextmanager` `camera_illumination()`; 10 Hz loop runs **only** during `LEDMode.PROCESSING` animation. | **0% idle SPI/CPU**; eliminates `CAMERA_READY` polling delay and prevents upload completion from clobbering white camera illumination mid-capture. |
| **`RealsenseCam`** | Dedicated process; 6.7 Hz idle poll waiting for `CAPTURE` ([RealsenseCamera.py](../../src/drivers/sensors/RealsenseCamera.py#L96)). | On-demand `async def capture(scan_ts)` executed via `run_sync` on `realsense_limiter(1)`. `librealsense2`, `numpy`, and `Pillow` release the GIL. | **Identical capture speed (~0.6–0.8 s)**, minus up to 350 ms of `loopTime` + `sleep(0.2)` barrier polling delay. |
| **`MLX90640`** | Dedicated process; 20 Hz idle poll waiting for `CAPTURE` ([MLX90640.py](../../src/drivers/sensors/MLX90640.py#L82)); zero-sleep `0x8000` status spin inside `adafruit_mlx90640`. | On-demand `async def capture(scan_ts)` via `LockedI2C` acquiring `i2c_lock` **per wire transfer** with 2–5 ms `dataReady==0` yield + `Pillow` encode outside `i2c_lock`. | **0 idle wakeups/sec & zero BSEC starvation:** worst-case bus hold drops to one subpage transfer (`~37.5 ms` at 400 kHz). |
| **`SoundController`** | Dedicated process; 20 Hz idle poll checking audio `Event`s ([SoundController.py](../../src/drivers/sensors/SoundController.py#L38)); returns in-memory `float32` + Silero VAD waveform via `Queue`. | On-demand `async def play_prompt(clip)` and `async def record()` serialized on `audio_limiter(1)` (`PyAudio` PortAudio C calls & ONNX Silero VAD release the GIL), returning in-memory `float32` audio directly. | **Identical live-VAD capture**, 0 idle wakeups/sec, and zero risk of muted-event deadlocks. |
| **`BluetoothDriver` & `WiFiManager`** | Dedicated process running `asyncio.run()` + blocking `subprocess.run(["nmcli", ...])` every 10 s ([NetworkDriver.py](../../src/drivers/NetworkDriver.py#L464-L485)). | Runs natively on the main `asyncio` loop; `nmcli`/`iwlist` use `await anyio.run_process(...)` with 15 s timeouts. | **More responsive BLE GATT:** Wi-Fi scans no longer freeze BLE characteristic reads/writes; credential updates via [DeviceKeyManager.py](../../src/drivers/DeviceKeyManager.py) are immediately visible in-process. |
| **`AsyncPublisher`** | Dedicated process (`nice +10`); polls `dataQueue` / `pretranscribeQueue`, runs Parakeet-TDT ONNX ASR, persists to SQLite WAL [OfflineScanQueue](../../src/helpers/scan_queue.py), and uploads via sync `httpx.Client` ([AsyncPublisher.py](../../src/drivers/sensors/AsyncPublisher.py#L39-L103)). | Awaits `MemoryObjectReceiveStream` for pre-transcription and `ScanJob`s, reuses SQLite WAL [OfflineScanQueue](../../src/helpers/scan_queue.py) (`/firmware/data/queue.db`), runs Parakeet-TDT ONNX via executor, and uploads via `httpx.AsyncClient` with `ExitStack` and exponential backoff. | **0% idle CPU**, non-blocking network I/O, preserved pre-transcription overlap during load-cell settle, and ~200–350 MB lower container RAM across the consolidated runtime. |

---

## 4. Core Runtime Primitives to Introduce (`src/runtime/`)

Keep the new coordination layer under **~250 lines of standard Python + `AnyIO`** rather than building a custom framework:

1. **`src/runtime/events.py` *(new)*:**
   - Typed `SystemEvent` union (`LidClosed`, `LidOpened`, `WifiConnectivityChanged`, `MuteStateChanged`, `BluetoothStopped`).
   - Frozen dataclasses `EnvironmentalReading`, `WeightReading`, `CaptureFiles`, `SpeechAudio`, and `ScanSnapshot` (with `.to_legacy_driver_manager_dict()` so [RequestHandler](../../src/helpers/__init__.py#L226-L301) and [OfflineScanQueue](../../src/helpers/scan_queue.py) keep exact `/api/scan` metadata compatibility).
2. **`src/runtime/hardware.py` *(new)*:**
   - `HardwareExecutors`: owns shared `i2c_lock = threading.Lock()` plus named `anyio.CapacityLimiter(1)` instances (`i2c`, `spi_led`, `realsense`, `audio`) so hardware threads are strictly bounded.
   - `LockedI2C` (for Blinka `busio.I2C` / `MLX90640`, with status-poll yield support) and `LockedSMBus` (for `smbus2.SMBus` / `NAU7802`) enforcing per-transfer `i2c_lock` acquisition and clean `close()`/`deinit()` teardown.
   - `run_periodic(period_s, fn, *)`: monotonic deadline-compensated loop (`next_deadline = anyio.current_time() + period_s`) with cancellation propagation (`anyio.get_cancelled_exc_class()`).

*(Note: `OfflineScanQueue` in [src/helpers/scan_queue.py](../../src/helpers/scan_queue.py) already provides durable SQLite WAL persistence, backoff, dead-lettering, and post-ACK media cleanup; no new `offline_store.py` is required.)*

---


## 5. Phased Implementation Roadmap

> [!TIP]
> **Preserve Existing Hardware Fakes & Unit Tests**
> Keep hardware manipulation inside synchronous methods on each driver class (`initialize()`, `read_once()` / `capture_files(scan_ts)`, `close()`) and wrap them in thin async service adapters. That preserves the workstation hardware fakes in [bme688_test.py](../../src/tests/unit/sensors/bme688_test.py), [led_driver_test.py](../../src/tests/unit/sensors/led_driver_test.py), [mlx90640_test.py](../../src/tests/unit/sensors/mlx90640_test.py), and [realsense_camera_test.py](../../src/tests/unit/sensors/realsense_camera_test.py) with minimal churn.

### Phase 0 — Pre-Flight Dependency Promotion & Vendored `bme68x` I2C/GIL Patch
- Promote `anyio>=4.13.0` to a direct dependency in [pyproject.toml](../../pyproject.toml) (`uv lock --check` remains clean with zero new packages; `@pytest.mark.anyio` is already provided by `anyio.pytest_plugin`).
- Patch vendored [internal_functions.c](../../bme68x-python-library-bsec2.6.1.0/internal_functions.c), [internal_functions.h](../../bme68x-python-library-bsec2.6.1.0/internal_functions.h), and [bme68xmodule.c](../../bme68x-python-library-bsec2.6.1.0/bme68xmodule.c) *(kept in a dedicated commit separate from Python application changes)*:
  - Convert `pi3g_read()` and `pi3g_write()` to single atomic `ioctl(fd, I2C_RDWR, ...)` transactions using an explicit `i2c_addr` stored on `BMEObject` (eliminating split `write`+`read` and skipping `read` on `write` failure).
  - Wrap all blocking C I2C calls and `pi3g_delay_us()` (`nanosleep`) in `Py_BEGIN_ALLOW_THREADS` / `Py_END_ALLOW_THREADS` so running `BME688` inside the single Python process never stalls the `asyncio` event loop.
  - Expose split non-sleeping `trigger_bsec_measurement()` (returns `del_period_us` or `None` when not due) and `finish_bsec_measurement()` alongside `get_bsec_data()` so `BME688Service` releases `i2c_lock` and the worker thread during the 140–320 ms heater dwell.
  - *(Note: the earlier `4096 B` `work_buffer`, `heatr_dur`, `temperature_oversampling`, `temp_offset`, and FD cleanup bugs in `bme68xmodule.c` are already fixed on `main`.)*
- Add contract unit tests locking the exact `/api/scan` 4-file multipart JSON produced from `ScanSnapshot.to_legacy_driver_manager_dict()`.

### Phase 1 — Runtime Foundation (`src/runtime/`)
- Implement `src/runtime/events.py` and `src/runtime/hardware.py` (`HardwareExecutors`, `LockedI2C`, `LockedSMBus`, `run_periodic`) with `@pytest.mark.anyio` unit tests covering:
  - Deadline-compensated polling and cancellation propagation.
  - `CapacityLimiter` isolation (proving a hung camera thread does not delay a 3.0 s poller).
  - `i2c_lock` interleaving and max hold-time guarantees (proving `BME688`, `NAU7802`, and `MLX90640` never block each other across sleeps/waits).

### Phase 2 — Sensor & Peripheral Async Adapters
- **I2C Peripherals (`BME688`, `NAU7802`, `MLX90640`):**
  - Remove `multiprocessing.Value`/`Event` from driver constructors; accept `i2c_lock: threading.Lock` (defaulting to a local lock for standalone tests).
  - Refactor `NAU7802` to wrap `smbus2.SMBus(1)` in `LockedSMBus`, acquire `i2c_lock` for **1 sample at a time (`<0.5 ms`)**, sleep `await anyio.sleep(0.025)` **outside** the lock between reads into a rolling window, handle `OSError`/timeouts explicitly, expose `async def tare()`, and close `SMBus` on `close()` (coordinated with [load_cell_migration.md](load_cell_migration.md)).
  - Refactor `BME688` to run its 3.0 s LP measurement loop, 24-hour calibration state machine, and 6-hour/shutdown atomic state checkpoints as one unified async task (eliminating the competing `calibration_thread` vs. `measure()` lock dance while keeping `BalenaTagReporter`), using split trigger → `await anyio.sleep(del_period)` → read so `i2c_lock` is held `<1 ms` per phase.
  - Refactor `MLX90640` to pass `LockedI2C` into `adafruit_mlx90640.MLX90640(locked_i2c)`, throttle `dataReady == 0` status polls with a 2–5 ms yield outside `i2c_lock` + bounded subpage timeout, and expose `async def capture(scan_ts: float) -> CaptureFiles` (running `Pillow` colormap/resize outside `i2c_lock`).
- **GPIO, SPI, USB Camera & Audio (`LidSwitch`, `LEDDriver`, `RealsenseCam`, `SoundController`):**
  - Upgrade `LidSwitch` to dynamic `pinctrl-rp1` chip discovery + `gpiod` edge events (`Edge.BOTH`, `100 ms` debounce, `loop.add_reader(request.fd, ...)`), pushing `LidOpened` / `LidClosed` onto the `SystemEvent` stream, with an injected async polling fallback for `FakeGPIO`.
  - Refactor `LEDDriver` into `LEDService` (`auto_write=False`, dirty-only SPI writes) with `async def set_mode()`, `@asynccontextmanager async def camera_illumination()` (awaiting actual SPI render before yielding, and holding a priority lock until capture completes), and a background animation task active only in `LEDMode.PROCESSING`.
  - Refactor `RealsenseCam` to `async def capture(scan_ts: float) -> CaptureFiles` (accepting the shared `scan_ts` so all 4 media files share an exact timestamp).
  - Refactor `SoundController` to `async def play_prompt(prompt: AudioPrompt)` (immediate no-op when `is_muted=True`, eliminating muted boot deadlocks) and `async def record() -> SpeechAudio` (preserving in-memory `float32` + live Silero VAD endpointing and always returning a typed result or raising `CaptureError`—never hanging a caller).

### Phase 3 — Native Async Networking & Publisher Pipeline
- **`WiFiManager` & `BluetoothDriver`:**
  - Replace blocking `subprocess.run` calls in [NetworkDriver.py](../../src/drivers/NetworkDriver.py) with `await anyio.run_process(..., check=False)` inside `anyio.fail_after(15.0)`.
  - Run `bluez-peripheral` `ServiceCollection` + `Advertisement` as a child task of the root `anyio.TaskGroup` (removing the nested `asyncio.run()`), emitting `WifiConnectivityChanged`, `MuteStateChanged`, and `BluetoothStopped` directly to the `SystemEvent` stream and updating shared credentials via [DeviceKeyManager.py](../../src/drivers/DeviceKeyManager.py).
- **`RequestHandler` & `AsyncPublisher`:**
  - Add async methods on [RequestHandler](../../src/helpers/__init__.py#L99-L302) using a long-lived `httpx.AsyncClient` while preserving the existing `ExitStack` file-descriptor management and 4-file multipart payload.
  - Convert [AsyncPublisher.py](../../src/drivers/sensors/AsyncPublisher.py) into an async consumer reading pre-transcription hints and `ScanJob`s from `MemoryObjectReceiveStream`s, reusing SQLite WAL [OfflineScanQueue](../../src/helpers/scan_queue.py) (`/firmware/data/queue.db`), and running Parakeet-TDT-0.6B-v3 ONNX [AudioTranscriber.py](../../src/drivers/sensors/AudioTranscriber.py) inside a 1-worker `ProcessPoolExecutor` at `nice +10` (or dedicated thread limiter).

### Phase 4 — Orchestrator Cutover, Cleanup & Deployment Hardening
- Replace [MainController.py](../../src/drivers/MainController.py) and [main.py](../../src/main.py) with `anyio.run(run_firmware, backend="asyncio")` and `anyio.open_signal_receiver(signal.SIGINT, signal.SIGTERM)` for deterministic teardown (`LEDService` off, `BME688` shutdown checkpoint + `close_i2c`, `NAU7802`/`MLX90640` I2C close, RealSense stopped, `ProcessPoolExecutor` shut down, `BalenaTagReporter` closed).
- Remove [DriverManager.py](../../src/drivers/DriverManager.py), [ThreadedDriver.py](../../src/drivers/ThreadedDriver.py), and [DriverBase.py](../../src/drivers/DriverBase.py) (alongside [driver_manager_test.py](../../src/tests/unit/drivers/driver_manager_test.py) and [threaded_driver_test.py](../../src/tests/unit/drivers/threaded_driver_test.py)), replacing [main_controller_capture_test.py](../../src/tests/unit/drivers/main_controller_capture_test.py) with full async orchestrator tests (lid-close happy path, RealSense/MLX timeout & partial-file cleanup, muted open-lid boot, concurrent upload + capture LED priority, `SIGTERM` shutdown).
- Update manual hardware scripts (`src/tests/*Test.py`) to run via `anyio.run(...)`.
- Update [docker-compose.yml](../../deploy/docker-compose.yml) to add `init: true`, `stop_grace_period: 30s`, and `PYTHONUNBUFFERED=1`.
- Stage balenaOS host config `dtparam=i2c_arm_baudrate=400000` on one validation Pi 5 (separate from container release, requires explicit fleet approval and reboot).
- Update [architecture.md](../architecture.md) and record the decision in `docs/adr/0005-single-process-anyio-runtime.md`.

---

## 6. Verification & Hardware Acceptance Criteria

1. **Workstation Suite (`make check && make test`):**
   - All unit tests pass without hardware, DBus, GPIO, I2C, SPI, audio devices, or network access.
   - Dedicated `@pytest.mark.anyio` tests verify:
     - `collect_scan()` cancels/cleans up partial files cleanly when any single capture task exceeds `fail_after(15.0)` or raises an error.
     - `BME688` heater dwell, `MLX90640` `dataReady == 0` polls, and `NAU7802` 40 SPS reads release `i2c_lock` between wire transfers and never starve each other or stall an `asyncio` heartbeat timer.
     - Existing `/firmware/data/queue.db` SQLite records load, transcribe, and upload identically after upgrade.
     - `SIGTERM` triggers clean task-group cancellation and calls every driver's `close()` hook (including `BME688` shutdown state checkpoint) within `< 2 s`.
2. **Local ARM64 Container Build (`make image`):**
   - Verifies the patched `bme68x` C extension (`I2C_RDWR`, `Py_BEGIN_ALLOW_THREADS`, split trigger/finish API) compiles and imports cleanly on `linux/arm64`.
3. **Raspberry Pi 5 Hardware-in-the-Loop Validation *(requires explicit user approval before running `make hw` or Livepush)*:**
   - **Event-Loop & BSEC Timing Jitter:** During 10 consecutive lid-close scans with active RealSense `.ply` export and Parakeet-TDT ONNX transcription, `BME688` polling intervals remain within `3.0 s ± 0.18 s` (99th percentile) and `asyncio` event-loop lag stays `< 10 ms` across BME688 heater dwells.
   - **I2C Bus Integrity (tested at both 100 kHz and staged 400 kHz):** Zero `pi3g_read`/`pi3g_write` errors, zero `MLX90640` retry aborts, and zero `NAU7802` timeout or phantom `0`/`-1` weight spikes across ≥15 minutes of concurrent `NAU7802` + `BME688` + `MLX90640` activity.
   - **Resource Footprint:** Idle CPU drops near `0–2%`, container RSS drops by `> 200 MB`, and `balena stop` exits cleanly on `SIGTERM` before Docker's grace timeout.
4. **Rollback Path:**
   - Because `/firmware/data/{queue.db,bme688_state.txt,api_credentials.json,config.json}` paths and formats remain unchanged, rolling a device back to the prior GHCR `sha-<commit>` image preserves calibration curves, credentials, and unsent offline scans.
   - If `dtparam=i2c_arm_baudrate=400000` causes signal-integrity errors on a bin's Qwiic harness, reverting that balenaOS device variable restores `100000` on reboot with no firmware rollback needed.

---

## 7. Open Design Decisions Before Execution

1. **`AudioTranscriber` isolation:** Run Parakeet-TDT-0.6B-v3 ONNX in a **1-worker `ProcessPoolExecutor` at `nice +10`** (isolates ~650 MB model weights and 3-thread CPU bursts from sensor/BLE timing; 2 processes total) vs. a **dedicated worker thread** (`CapacityLimiter(1)`; 1 process total).
2. **`BME688` unlocked heater dwell API:** Add explicit **`trigger_bsec_measurement()` / `finish_bsec_measurement()`** C methods (recommended: frees both `i2c_lock` and the worker thread during the 140–320 ms dwell) vs. keeping the monolithic `get_bsec_data()` API and moving `i2c_lock` acquisition inside `pi3g_read`/`pi3g_write`.
3. **Timing of `NAU7802` hardware fixes:** Fold the full [load_cell_migration.md](load_cell_migration.md) calibration/LDO/no-boot-tare changes into Phase 2 of this migration vs. keeping Phase 2 scoped strictly to `LockedSMBus` + 25 ms per-sample async pacing + explicit `OSError` checks.
