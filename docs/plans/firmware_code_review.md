# Smart Compost Bin Firmware — Comprehensive Code Review

> [!NOTE]
> **Audit Scope & Methodology:** Read-only review of the Raspberry Pi 5 firmware repository (sensor drivers, multiprocessing orchestration, offline persistence, BLE/Wi-Fi provisioning, Docker/balenaOS packaging, CI/CD, tests, and observability). Every Critical and High finding was independently fact-checked against source files, `.venv` library boundaries, and vendored C wrappers (`bme68xmodule.c`). No hardware scripts, live APIs, or Balena operations were executed.

---

## Executive Summary

The repository has strong recent foundational work—`uv.lock`, offline `faster-whisper` model packaging, `AGENTS.md`, `tools/validate_repository.py`, and `Dockerfile.dev`. However, **production reliability, sensor accuracy/calibration, security, and balenaOS fleet operations have severe systemic gaps** that will cause field hangs, silent data corruption, SD-card wear-out, and unrecoverable OTA regressions.

### Top 6 Systemic Risks

1. **Guaranteed field deadlocks & broken shutdown:** `ThreadedDriver.kill()` shadows `multiprocessing.Process.kill()` in the parent process, `main.py` ignores `SIGTERM` (sent by balenaOS on stop/update), `DriverManager` never supervises `proc.is_alive()`, and unbounded `Event`/`Pipe.recv()` waits hang the bin permanently on any single peripheral glitch—or deterministically on any muted open-lid boot.
2. **Broken sensor calibration & silent data corruption:** Boot-time NAU7802 taring wipes existing compost weight after every reboot/update; `PyNAU7802` returns silent `0`/`-1` on I2C errors producing huge phantom weights; BME688 has a hardcoded uncalibrated `-5 °C` offset, a dual-thread BSEC polling race, and C-wrapper bugs (missing forced-mode heater wait, `238 B` vs `4096 B` BSEC `work_buffer`, and a `set_bsec_state` segfault); MLX90640's `-273.15 °C` factory-bad pixels collapse thermal colormaps.
3. **Offline data loss & SD-card wear-out:** `AsyncPublisher` opens `cachedData.dat` with `"w"` (non-atomic truncation), rewrites the entire file **once per second while offline (~86,400 rewrites/day)**, leaks 5 file descriptors per upload retry, crash-loops on any missing media file, and fails to truncate trailing bytes on `JSONDecodeError` recovery.
4. **Unauthenticated BLE attack surface & broken credential provisioning:** `APISetupService` mutates `os.environ` inside the `BluetoothDriver` child process only (so `AsyncPublisher` never sees provisioned keys), while permanent unauthenticated BLE advertising exposes raw `FASTAPI_KEY` (`ABC2`) and a destructive wipe (`BEF1`) that deletes `cachedData.dat`, `bme688_state.txt`, and `config.json`.
5. **Broken USB hotplug & risky CI/CD releases:** `UDEV=on` in `deploy/docker-compose.yml` is a no-op on `ghcr.io/astral-sh/uv:python3.14-bookworm` (no `udevd`), threatening RealSense D401 and USB audio recovery; pushes to `env_modernization` overwrite production `:latest` with no digest pinning or rollback provenance.
6. **Zero PR test execution & blind fleet observability:** `repository-checks.yml` runs zero unit tests, `make test` always exits 2 (`pytest` undeclared), `commitID` is hardcoded `None`, `diagnostics/getLogs.sh` is non-functional on balenaOS (and leaks API tokens via `curl -v`), and there is no worker watchdog or container `HEALTHCHECK`.

---

## Architecture & Failure Propagation Map

```mermaid
flowchart TD
    Balena["balenaOS Engine (SIGTERM / OTA / USB hotplug)"] -->|"SIGTERM ignored; UDEV=on no-op"| Main["src/main.py (PID 1, no init)"]
    Main --> MC["MainController (unbounded waits & Pipe.recv)"]
    MC --> DM["DriverManager (no proc.is_alive() supervision)"]

    DM --> RS["RealsenseCamera (24/7 stream, no try/except, silent pipe omission)"]
    DM --> MLX["MLX90640 (bad pixels -273.15C, 3x reads, uncaught OSError/RuntimeError)"]
    DM --> NAU["NAU7802 (4.5V LDO on 3.3V, silent 0/-1 I2C, boot tare)"]
    DM --> BME["BME688 (dual-thread race, -5C offset, C-wrapper bugs)"]
    DM --> LID["LidSwitch (1000Hz poll, no debounce/bias, enum init bug)"]
    DM --> LED["LEDDriver (5x SPI bursts, CAMERA ack race)"]
    DM --> SND["SoundController / Mic / Speaker (unbounded amixer loop, PyAudio crash)"]
    DM --> PUB["AsyncPublisher (non-atomic cache, 86k writes/day, FD leak, verify=False)"]
    DM --> BLE["BluetoothDriver (child-only env, unauth key leak & data wipe)"]

    NAU -.->|"Unlocked /dev/i2c-1 contention"| I2C["I2C Bus 1 (100 kHz kernel default)"]
    MLX -.-> I2C
    BME -.-> I2C
```

---

## 1. Sensor Accuracy, Calibration & Hardware Reliability Findings

### Critical

#### 1.1 Intel RealSense D401: Unhandled `RuntimeError`s & Permanent Scan Deadlocks
- **Files:** [RealsenseCamera.py](../../src/drivers/sensors/RealsenseCamera.py#L90-L98), [RealsenseCamera.py](../../src/drivers/sensors/RealsenseCamera.py#L111-L169), [MainController.py](../../src/drivers/MainController.py#L248-L259), [ThreadedDriver.py](../../src/drivers/ThreadedDriver.py#L35-L42)
- **Root Cause:**
  - `set_option(rs.option.enable_auto_white_balance, False)` (`L96-98`) sits outside `initialize()`'s `try/except RuntimeError` (`L72-93`), and `measure()` (`L118-158`) has no `try/except` at all. Any USB disconnect/reset kills the worker process.
  - When `not self.initialized` (`L113-115`), `measure()` clears `CAPTURE` **without sending on `controllerConnection`**, causing `MainController.py:257` (`recv()`) to block forever.
  - When `try_wait_for_frames()` times out (`L167-168`), `CAPTURE` is never cleared and there is no retry cap or USB reset recovery (`hardware_reset()` at `L40-41` is commented out), deadlocking `MainController.py:248-253` indefinitely with white flash LEDs stuck ON.
- **Fix:** Wrap all `librealsense2` calls (`initialize` options + `measure`) in `try/except`. On timeout/USB error, retry up to *N* times with pipeline restart + `dev.hardware_reset()` + backoff, and **always** send a structured result/error dict over the pipe before clearing `CAPTURE`.

#### 1.2 MLX90640 Thermal Camera: `-273.15 °C` Bad Pixels Collapse Colormap, 3× Redundant Reads, Uncaught Exceptions & All-Zero Crash
- **Files:** [MLX90640.py](../../src/drivers/sensors/MLX90640.py#L58-L70), [MLX90640.py](../../src/drivers/sensors/MLX90640.py#L84-L94), [MLX90640.py](../../src/drivers/sensors/MLX90640.py#L113-L125) (boundary: `adafruit_mlx90640.py:132-167,254-257`)
- **Root Cause:**
  - `adafruit_mlx90640._CalculateTo()` sets factory-bad/outlier pixels (up to 4 allowed by Melexis spec) to `-273.15`. `frame_to_image()` (`L87-88`) computes `MIN_TEMP = np.min(frame)`, crushing the entire real 15–40 °C compost range into the top ~3% of the colormap.
  - The retry loop (`L60-64`) has **no `break` on success**, unconditionally capturing 3 full frames per scan (3× I2C contention and latency).
  - `L63` catches only `ValueError`, omitting `RuntimeError` (`"Too many retries"`, `"Frame data error"`) and `OSError` (I2C NACK/timeout), killing the worker and deadlocking `MainController.py:250,258`.
  - If all 3 retries fail via `ValueError`, `frame` stays all-zeros (`MIN_TEMP == MAX_TEMP == 0`), producing division-by-zero → `NaN` → `astype(int)` = `-2^63` → `IndexError` at `L124`.
  - Upstream `_GetFrameData()` loops `while dataReady == 0:` without a timeout, and `getFrame()` does not verify distinct subpages 0 and 1 (risking half-checkerboard zeros).
- **Fix:** Interpolate `-273.15` / non-finite / out-of-range (`< -40` or `> 300 °C`) pixels from valid neighbors before normalization; add `break` on success; catch `(ValueError, RuntimeError, OSError)` with bounded retry/timeout; guard `MAX_TEMP - MIN_TEMP < 1e-6`; always reply on the pipe and clear `CAPTURE`.

#### 1.3 NAU7802 Load Cell: Silent `0`/`-1` I2C Corruption, `calFactor=0` Crash, and 4.5 V LDO Dropout on 3.3 V Supply
- **Files:** [NAU7802.py](../../src/drivers/sensors/NAU7802.py#L22-L32), [NAU7802.py](../../src/drivers/sensors/NAU7802.py#L50-L67), [NAU7802.py](../../src/drivers/sensors/NAU7802.py#L72-L97) (boundary: `PyNAU7802/nau7802.py:50-85,114-127,262-283`)
- **Root Cause:**
  - `PyNAU7802.getRegister()` returns `-1` on `OSError`. `available()` evaluates `bool(-1 & mask)` → **always `True`** on a disconnected bus, and `getReading()` returns `False` (`0`). Worse, `getAverage(25)` at 40 SPS needs ≥625 ms minimum against a hardcoded 1.0 s timeout and silently returns `0` on timeout. `getWeight()` then computes `(0 - zeroOffset) / calFactor`, injecting massive phantom weight spikes into `self.data["weight"]` without any error log.
  - `NAU7802.initialize()` sets `NAU7802_LDO_4V5` (`L62`). Per the NAU7802 datasheet, the internal LDO requires **`DVDD >= VLDO + 0.3 V`**; on a 3.3 V Qwiic/Pi rail, 4.5 V forces the LDO into unregulated dropout, coupling supply noise directly into bridge excitation. All `setSampleRate`/`setGain`/`setLDO`/`calibrateAFE` return codes are ignored.
  - `if self.nau is None` (`L73`) fails to guard a failed `begin()` (`L51` already constructed `self.nau`), so a disconnected chip loops forever emitting bogus weights. Default `calibration_factor = 0` (`L22,65`) causes `ZeroDivisionError`.
- **Fix:** Use `NAU7802_LDO_3V0` (for 3.3 V DVDD) and match gain (`GAIN_64`/`GAIN_128`) to the load cell's mV/V rating; validate `calFactor != 0` and all register-write return codes; guard `measure()` on `self.initialized`; replace `PyNAU7802.getWeight()` with explicit `OSError`/timeout-checked raw reads, post-calibration settling discard, and median/trimmed-mean outlier rejection.

#### 1.4 BME688 + BSEC C-Wrapper: Dual-Thread Race, Hardcoded `-5 °C` Offset, Missing Heater Wait, Undersized `work_buffer` & `set_bsec_state` Segfault
- **Files:** [BME688.py](../../src/drivers/sensors/BME688.py#L63-L88), [BME688.py](../../src/drivers/sensors/BME688.py#L95-L128), [BME688.py](../../src/drivers/sensors/BME688.py#L176-L237), [BME688.py](../../src/drivers/sensors/BME688.py#L254-L267), [bme68xmodule.c](../../bme68x-python-library-bsec2.6.1.0/bme68xmodule.c#L72), [bme68xmodule.c](../../bme68x-python-library-bsec2.6.1.0/bme68xmodule.c#L1150-L1245), [bme68xmodule.c](../../bme68x-python-library-bsec2.6.1.0/bme68xmodule.c#L1400-L1535)
- **Root Cause:**
  - **Dual-thread race (`BME688.py:105,194`):** During 24 h burn-in, both `measure()` and `_run_calibration_thread()` call `get_bsec_data()` every 1 s. Whichever thread catches the 3 s BSEC tick consumes the sample while the other gets `None`, starving either scan readings or calibration progress. The inner `while state is None:` loop (`L192-197`) also ignores `self.is_calibrating`, blocking `STOP_CALIBRATION`.
  - **Uncalibrated `-5 °C` temperature offset (`bme68xmodule.c:72`):** `BME688.py` never calls `set_temp_offset()`, silently inheriting the C-wrapper's hardcoded `temp_offset = 5` °C subtraction (which also biases heat-compensated RH upward by ~10–15%).
  - **Missing forced-mode heater wait & oversampling bug (`bme68xmodule.c:1150,1178`):** `bme_get_bsec_data()` calculates forced-mode delay with `shared_heatr_dur` (`0` in forced mode) instead of `heatr_conf.heatr_dur` (100–320 ms), reading before gas heating completes; `L1150` also passes `pressure_oversampling` twice instead of `temperature_oversampling`.
  - **Undersized `work_buffer` & `set_bsec_state` segfault (`bme68xmodule.c:121-125,1400,1447,1480,1519-1535`, `BME688.py:77,258-264`):** `bsec_interface.h` requires `BSEC_MAX_WORKBUFFER_SIZE` (**4096 B**), but `bme68xmodule.c` passes only `238 B` (`BSEC_MAX_STATE_BLOB_SIZE`) to `bsec_get_state`/`bsec_set_state` and `1943 B` to `get/set_configuration`, causing state restore to fail silently while `BME688.py:77-78` ignores the return code and marks `calibrated = 1`. Worse, `bme_set_bsec_state` only checks `state_size > 238`, so a truncated list causes an out-of-bounds `PyList_GetItem` `NULL` dereference (**segfault**). `bme68x_new` (`L121-125`) also stores dangling stack-local array pointers in `self->heatr_conf`. Non-atomic state file writes + naive `[1:-1].split(",")` parsing crash `initialize()` on truncated/trailing-newline files.
- **Fix:** Remove the duplicate thread and track burn-in/state persistence directly inside `measure()`. Patch `bme68xmodule.c` (`heatr_conf.heatr_dur`, `temperature_oversampling`, 4096 B `work_buffer`, exact `state_size != BSEC_MAX_STATE_BLOB_SIZE` check, heap/member heater profiles, FD cleanup). Measure real Pi 5 enclosure self-heating to configure `temp_offset`. Persist BSEC state atomically (JSON/binary + checksum + temp/`fsync`/`os.replace`) every 6–12 h once `iaq_accuracy >= 2` and on clean shutdown; verify `set_bsec_state() == 0` before setting `calibrated = 1`.

---

### High

#### 1.5 RealSense D401: Un-synchronized LED Flash / AE / AWB & 24/7 Continuous Streaming
- **Files:** [RealsenseCamera.py](../../src/drivers/sensors/RealsenseCamera.py#L27), [RealsenseCamera.py](../../src/drivers/sensors/RealsenseCamera.py#L57-L75), [RealsenseCamera.py](../../src/drivers/sensors/RealsenseCamera.py#L95-L98), [MainController.py](../../src/drivers/MainController.py#L242-L245), [LEDDriver.py](../../src/drivers/sensors/LEDDriver.py#L53)
- **Root Cause:** The pipeline runs 30 FPS 24/7 while idle (increasing USB/CPU heat inside the sealed lid, biasing BME688 & MLX90640). On capture, `MainController` sets `LEDDriver.CAMERA`, sleeps a blind `0.4 s` (up to `0.1 s` lost to `LEDDriver.loopTime`), and grabs the first frame without verifying LED-on completion or auto-exposure convergence. Disabling AWB immediately after `pipeline.start()` (`L96-98`) without setting a calibrated manual `rs.option.white_balance` Kelvin value locks in whatever unlit startup white balance occurred.
- **Fix:** Stop/start the pipeline per scan (or flush 5–15 warmup frames after an explicit `LEDDriver.CAMERA_READY` handshake); under fixed enclosed SK6812 white-LED illumination, set a calibrated deterministic manual white balance and locked (or convergence-verified) exposure/gain.

#### 1.6 Shared `/dev/i2c-1` Contention Across 3 Processes + Non-Atomic BME688 Transactions
- **Files:** [NAU7802.py](../../src/drivers/sensors/NAU7802.py#L52), [MLX90640.py](../../src/drivers/sensors/MLX90640.py#L44-L62), [BME688.py](../../src/drivers/sensors/BME688.py#L66-L105), [internal_functions.c](../../bme68x-python-library-bsec2.6.1.0/internal_functions.c#L35-L50)
- **Root Cause:** Three separate processes hit `/dev/i2c-1` simultaneously without locking (`NAU7802` polls every 1 ms continuously; `MLX90640` performs 1664-byte chunked reads; `BME688`'s `pi3g_read` uses separate `write(reg)` + `read(len)` syscalls instead of atomic `ioctl(I2C_RDWR)`). Additionally, `MLX90640.py:44-48` passes `frequency=8000000` (ignored by Blinka on Linux, leaving `/dev/i2c-1` at 100 kHz default), sets wrong attribute `refreshRate` instead of `refresh_rate` (benign only because POR default is 2 Hz), and omits `try/except` in `initialize()`.
- **Fix:** Serialize `/dev/i2c-1` via `fcntl.flock` on `/tmp/i2c1.lock` (or a single I2C bus broker process), pace NAU7802 polling to 40 SPS (`0.025 s`), configure `dtparam=i2c_arm_baudrate=400000` (NAU7802 ceiling) in balenaOS device config, fix `self.mlx.refresh_rate`, and convert `pi3g_read` to combined `I2C_RDWR`.

#### 1.7 NAU7802 Boot-Tare Wipes Compost Weight, `startingWeight` Race & Image-Baked Calibration
- **Files:** [CalibrationDetails.json](../../src/CalibrationDetails.json), [NAU7802.py](../../src/drivers/sensors/NAU7802.py#L79-L125), [MainController.py](../../src/drivers/MainController.py#L95-L100), [MainController.py](../../src/drivers/MainController.py#L161-L164), [MainController.py](../../src/drivers/MainController.py#L268-L274), [load_cell_test.py](../../src/load_cell_test.py#L30-L37)
- **Root Cause:**
  - `MainController.initialSetup()` (`L162-164`) tares the scale on **every boot/restart**, zeroing out any compost already in the bin (causing negative `total_weight` when emptied).
  - `NAU7802.tareScale()` clears `TARE` without updating `data["weight"].value` (stale for ~2.5 s) and averages only 8 samples vs 100 in `measure()`. `MainController.py:96-100` immediately computes `startingWeight = weight - initialWeight` (always `0.0` or race noise).
  - `collectData()` reads `weight` three separate times across `L271`, `L274` (`getJSON()`), and `L180` (`startingWeight`) while `NAU7802` mutates it concurrently.
  - `CalibrationDetails.json` (`42.1825`) is baked into `/firmware/src/` (fleet-wide constant, wiped on OTA); `calibrate()` uses only a 100 g reference mass with 8 samples and prints without saving; `load_cell_test.py:37` labels the same gram factor as `"kg"`.
- **Fix:** Store per-device `{calibration_factor, zero_offset, unit, calibrated_at_utc, calibration_mass_g}` atomically in `/firmware/data/calibration/nau7802.json`. Remove automatic boot-tare (tare only on explicit empty-bin command). Snapshot `current_weight` once per scan after stability verification (`stddev < threshold`) and derive `total_weight`, `weight_delta`, and next `startingWeight` from that single snapshot.

#### 1.8 BME688: BSEC 3 s Timing Violation, Dropped Calibration Telemetry & Cache-Clear State Erasure
- **Files:** [BME688.py](../../src/drivers/sensors/BME688.py#L32-L47), [BME688.py](../../src/drivers/sensors/BME688.py#L71-L80), [helpers/\_\_init\_\_.py](../../src/helpers/__init__.py#L220-L226), [NetworkDriver.py](../../src/drivers/NetworkDriver.py#L353-L361)
- **Root Cause:** BSEC 2.x LP mode allows `±6.25%` (`~187.5 ms`) jitter around its 3.0 s `next_call`, but `BME688.py:47` sleeps `1 s` (up to 33% overshoot), degrading/resetting IAQ calibration. `RequestHandler` drops `iaq_accuracy`, `calibrated`, `stabilization_status`, and `run_in_status`, making warm-up placeholders (`iaq=25/50`, `co2=500`) or dead-sensor `0.0`s indistinguishable from valid data. `DebugService._clearCache()` deletes every regular file in `../data/`, destroying `bme688_state.txt` and forcing a fresh 24 h burn-in.
- **Fix:** Sleep dynamically until `next_call` (or `loopTime = 0.1`); load the explicit `33v_3s_4d` BSEC config blob; isolate calibration files under `/firmware/data/calibration/` excluded from cache clears; additively extend the upload schema (coordinated with the server per [scan-upload.md](../protocols/scan-upload.md)) to include `iaq_accuracy` and sensor health flags.

#### 1.9 LidSwitch: Enum Comparison Bug, Missing Pull-Bias/Debounce, 1000 Hz Polling & Initial-State Race
- **Files:** [LidSwitch.py](../../src/drivers/sensors/LidSwitch.py#L29-L78), [MainController.py](../../src/drivers/MainController.py#L148)
- **Root Cause:** `gpiod.line.Value` is a non-int `Enum` (`0 == GPIOValue.INACTIVE` is `False`), missing the first edge transition; `initialize()` sets `initialized = 1` before sampling the pin (so `MainController.py:148` can read stale `Lid_State == 0` while the lid is open). `LineSettings` sets no `bias` and no `debounce_period`, polling at 1000 Hz (`DriverBase.loopTime = 0.001`). Hardcoding `"/dev/gpiochip0"` fails on older Pi 5 kernels where RP1 GPIO is `/dev/gpiochip4`.
- **Fix:** Discover `pinctrl-rp1` dynamically by chip label (fallback `/dev/gpiochip0`); configure explicit `bias`, `Edge.BOTH`, and `debounce_period=timedelta(milliseconds=100)`; seed `Lid_State` and `lastState` inside `initialize()` before setting `initialized = 1`; use blocking `wait_edge_events(timeout=0.1)` and release the request in `kill()`.

---

### Medium & Low (Sensors)

| Severity | Finding | Location | Recommended Fix |
| --- | --- | --- | --- |
| **Medium** | **RealSense depth colormap ignores `get_depth_scale()` & discards `rs.colorizer`** (`alpha=0.03` happens to yield 45–165/255 at D401/D405 0.1 mm scale for 0.15–0.55 m, clipping >0.85 m, but crushes contrast to 4–16/255 on 1 mm cameras; `colorized` at `L142` is computed and thrown away) | [RealsenseCamera.py](../../src/drivers/sensors/RealsenseCamera.py#L53), [RealsenseCamera.py](../../src/drivers/sensors/RealsenseCamera.py#L142-L147) | Query `depth_sensor.get_depth_scale()`, normalize explicitly to bin physical depth window (e.g., `0.07–0.60 m`), and remove duplicate colorizer work. |
| **Medium** | **RealSense unchecked `cv2.imwrite()`, non-atomic writes, 15–30 MB ASCII `.ply` files** without decimation/intrinsics | [RealsenseCamera.py](../../src/drivers/sensors/RealsenseCamera.py#L150-L158), [RealsenseCamera.py](../../src/drivers/sensors/RealsenseCamera.py#L185-L191) | Check `cv2.imwrite()` return & file size, write atomically via `.tmp` + `os.replace()`, log intrinsics/`depth_scale`, evaluate decimation/binary PLY with server consumer. |
| **Medium** | **MLX90640 non-radiometric JPEG-only output & `OPENAIR_TA_SHIFT = 8` enclosed-lid bias** | [MLX90640.py](../../src/drivers/sensors/MLX90640.py#L66-L94), [MLX90640.py](../../src/drivers/sensors/MLX90640.py#L172-L179) | Use a fixed physical temperature scale (or record `min_temp`/`max_temp`/`ta_c` metadata), validate enclosed `Ta` shift, and accept shared scan timestamp from `MainController`. |
| **Medium** | **LEDDriver 5× redundant SPI writes/frame (`auto_write=True` + `.show()`), hardcoded `16`, `LEDMode` 1-tuple commas** | [LEDDriver.py](../../src/drivers/sensors/LEDDriver.py#L22-L27), [LEDDriver.py](../../src/drivers/sensors/LEDDriver.py#L61-L132) | Set `auto_write=False`, transmit only on dirty state, use `self.pixel_count`, remove trailing commas from `LEDMode`, add `CAMERA_READY` ack + `pixels.deinit()` in `kill()`. |
| **Medium** | **Standalone HIL/calibration scripts crash on startup** (`DriverManager.py:66` assumes `BME688` exists; `ledTest.py:22`, `realsenseTestLeds.py:27`, `soundTest.py:18`, `bluetoothTest.py:23` have stale constructor signatures) | [DriverManager.py](../../src/drivers/DriverManager.py#L66), [calibrateNAU.py](../../src/tests/calibrateNAU.py#L15), [ledTest.py](../../src/tests/ledTest.py#L22), [soundTest.py](../../src/tests/soundTest.py#L18), [bluetoothTest.py](../../src/tests/bluetoothTest.py#L23) | Guard `self.data.get("BME688")` in `DriverManager`, update HIL script constructors, and add a CI smoke check verifying script imports/signatures. |
| **Medium** | **Missing `kill()` resource cleanup** (`SMBus`, `gpiod` request, BME688 I2C FD + `malloc` leak in `bme68xmodule.c:59-62`, SPI `deinit`) | [NAU7802.py](../../src/drivers/sensors/NAU7802.py), [LidSwitch.py](../../src/drivers/sensors/LidSwitch.py), [BME688.py](../../src/drivers/sensors/BME688.py#L243-L244), [LEDDriver.py](../../src/drivers/sensors/LEDDriver.py#L152-L155) | Implement deterministic `kill()` cleanup in every driver and close native handles cleanly. |
| **Low** | **SK6812 SPI `bit0=0b10000000` (156 ns) sits at 150 ns min timing edge**; dead code (`_exportRGBD` with swapped `r,g,b`, `map_value`); BME688 logs normal progress at `ERROR` | [LEDDriver.py](../../src/drivers/sensors/LEDDriver.py#L61), [RealsenseCamera.py](../../src/drivers/sensors/RealsenseCamera.py#L193-L208), [BME688.py](../../src/drivers/sensors/BME688.py#L185-L210) | Validate `bit0=0b11000000` (312.5 ns) at explicit `6400000` Hz; demote BME688 progress logs to `INFO`; prune dead code. |

---

## 2. Orchestration, Multiprocessing/IPC, Persistence & Networking Findings

### Critical

#### 2.1 Broken Process Shutdown & Missing `SIGTERM` Handling
- **Files:** [ThreadedDriver.py](../../src/drivers/ThreadedDriver.py#L13), [ThreadedDriver.py](../../src/drivers/ThreadedDriver.py#L47-L49), [DriverManager.py](../../src/drivers/DriverManager.py#L257-L259), [main.py](../../src/main.py#L26-L34)
- **Root Cause:** `ThreadedDriver` subclasses `multiprocessing.Process` and overrides `kill()` to set `self.isRunning = False` and call `self.driver.kill()`. When `DriverManager.kill()` calls `proc.kill()`, it executes in the **parent** process (mutating an unshared parent boolean and calling `kill()` on uninitialized parent driver objects), shadows `Process.kill()`, and never calls `terminate()` or `join()`. Meanwhile, `main.py` only catches `KeyboardInterrupt` (`SIGINT`), ignoring `SIGTERM` from balenaOS.
- **Fix:** Replace `isRunning` with a `multiprocessing.Event` (`stop_event`), rename `ThreadedDriver.kill` to `stop()`, install `SIGTERM`/`SIGINT` handlers in `main.py`, and have `DriverManager.kill()` set `stop_event`, `join(timeout=5)`, then `terminate()` / `Process.kill()` + `join()` stragglers.

#### 2.2 Multiple Permanent Deadlocks Across `MainController`
- **Files:** [MainController.py](../../src/drivers/MainController.py#L111-L164), [MainController.py](../../src/drivers/MainController.py#L248-L258), [SoundController.py](../../src/drivers/sensors/SoundController.py#L171-L200)
- **Root Cause:** No wait loop or `Pipe.recv()` has a timeout, `ThreadedDriver.run()` has no `except Exception` guard, and `DriverManager` never checks `proc.is_alive()`. Guaranteed deadlocks include:
  1. **Muted open-lid boot hang:** `MainController.py:150-152` sets `SoundController.CLOSE_LID_TO_TARE` without checking `self.isMuted`, while `SoundController.py:171` ignores and **never clears** it when `isMuted` is `True`.
  2. **Silent pipe omissions:** Uninitialized `Realsense` (`RealsenseCamera.py:113-115`) and `SoundController` after 3 failed record retries (`SoundController.py:183-200`) clear their event without writing to their pipe, hanging `MainController.py:256-257` forever.
  3. **Unclearable capture events:** Uninitialized `MLX90640` (`MLX90640.py:55-56`) and RealSense frame timeout (`RealsenseCamera.py:167-168`) never clear `CAPTURE`.
- **Fix:** Enforce bounded deadlines on all waits and `conn.poll(timeout)` before `recv()`; monitor `proc.is_alive()` with bounded restart/backoff; always send an explicit status/error envelope on pipes (or use a correlation-ID response queue); always clear `SoundController` events even when muted.

#### 2.3 Non-Atomic `cachedData.dat` Writes, Broken JSON Recovery & Delete-Before-Commit
- **Files:** [AsyncPublisher.py](../../src/drivers/sensors/AsyncPublisher.py#L48-L56), [AsyncPublisher.py](../../src/drivers/sensors/AsyncPublisher.py#L89-L90), [AsyncPublisher.py](../../src/drivers/sensors/AsyncPublisher.py#L117-L123)
- **Root Cause:** `cachedData.dat` is truncated in-place via `open(..., "w")` without temp-file + `fsync` + `os.replace()`. On `JSONDecodeError` at boot (`L52-56`), it wipes `loadedData = {}` and calls `file.seek(0); json.dump({}, file)` **without `file.truncate()`**, leaving trailing corrupt bytes. Furthermore, `L117-123` deletes media files *before* removing the UID from `cachedData.dat`—a crash mid-delete causes an infinite `FileNotFoundError` crash-loop on reboot.
- **Fix:** Replace `cachedData.dat` with SQLite (WAL mode) at `/firmware/data/queue.db` (or atomic temp-file + `fsync` + `os.replace()` + directory `fsync`). Quarantine corrupt files instead of wiping; commit ACK state before deleting media (ignoring `FileNotFoundError` during cleanup).

#### 2.4 File Descriptor Leak & Uncaught `FileNotFoundError` Poison-Pill Crash
- **Files:** [helpers/\_\_init\_\_.py](../../src/helpers/__init__.py#L213-L217), [helpers/\_\_init\_\_.py](../../src/helpers/__init__.py#L240-L260), [AsyncPublisher.py](../../src/drivers/sensors/AsyncPublisher.py#L112-L118)
- **Root Cause:** `files = [("files", open(fileNames[k], "rb")) for k in file_keys]` (`L240`) never closes the 5 file handles and runs outside the `try/except` block (`L243-253`). Repeated upload retries exhaust file descriptors (`EMFILE`), and any missing media file throws unhandled `FileNotFoundError`, killing `AsyncPublisher` permanently (and crash-looping on restart).
- **Fix:** Open all upload files inside `with contextlib.ExitStack() as stack:` inside the `try` block; classify missing-file / 4xx schema failures as non-retryable dead-letter records instead of crashing.

#### 2.5 Tight Retry Busy-Loop, Repeated Whisper Re-Transcription & ~86,400 SD-Card Rewrites/Day
- **Files:** [AsyncPublisher.py](../../src/drivers/sensors/AsyncPublisher.py#L80-L109), [AsyncPublisher.py](../../src/drivers/sensors/AsyncPublisher.py#L153-L167)
- **Root Cause:** Every pop from `dataQueue` unconditionally rewrites `cachedData.dat` (`L89-90`), even while offline (`L163-167`, `sleep(1)` → **~86,400 full file rewrites/day**). When `/api/health/heartbeat` succeeds (unauthenticated) while `/api/scan` returns 401/400/422/500, `self.isConnected` stays `True` and `AsyncPublisher` immediately re-runs full `faster-whisper` CPU transcription (`L95-100`) and re-uploads all 5 files with zero backoff and no dead-letter cap.
- **Fix:** Persist state only on state transitions; cache the computed `transcription` in the record so retries never re-transcribe; implement per-item exponential backoff with jitter (`next_attempt_at`), separate retryable (5xx/429/network) from terminal (400/422/missing files) and auth-blocked (401/403) failures, and block on `dataQueue.get(timeout=...)`.

#### 2.6 TLS Certificate Verification Disabled (`verify=False`) on All HTTPS Requests
- **Files:** [helpers/\_\_init\_\_.py](../../src/helpers/__init__.py#L143), [helpers/\_\_init\_\_.py](../../src/helpers/__init__.py#L183), [helpers/\_\_init\_\_.py](../../src/helpers/__init__.py#L242)
- **Root Cause:** `httpx.Client(verify=False)` disables certificate verification on heartbeats and scan uploads, enabling MITM theft of `FASTAPI_KEY` and household media or forged `{"status": true}` ACKs that delete local scans.
- **Fix:** Default to `verify=True` (system CA store) with an optional `API_CA_BUNDLE` / `SSL_CERT_FILE` override if the server uses a campus/private CA.

#### 2.7 Broken BLE API Provisioning + Unauthenticated GATT Key Exfiltration & Data Wipe
- **Files:** [NetworkDriver.py](../../src/drivers/NetworkDriver.py#L320-L342), [NetworkDriver.py](../../src/drivers/NetworkDriver.py#L353-L364), [NetworkDriver.py](../../src/drivers/NetworkDriver.py#L384-L395), [NetworkDriver.py](../../src/drivers/NetworkDriver.py#L484-L492)
- **Root Cause:**
  1. `APISetupService.setAPIKey` (`L329-336`) writes `os.environ` only inside the `BluetoothDriver` child process—`AsyncPublisher` never sees the change and it vanishes on restart. JSON key accesses (`L330-332`) also sit outside `try/except`.
  2. `BluetoothDriver` registers `NoIoAgent` with no pairing/encryption flags and advertises forever (never stopping after 5 min despite `MainController.py:108`). Any nearby BLE client can read `ABC2` to steal `FASTAPI_KEY`, overwrite `ABC1`, delete Wi-Fi, or write `"True"` to `BEF1` (`_clearCache()`), erasing all files in `../data/` (`cachedData.dat`, `bme688_state.txt`, `config.json`).
- **Fix:** Persist API credentials atomically in a `0600` file under `/firmware/data/` reloaded by `AsyncPublisher` via IPC/mtime; enforce BLE pairing/encryption and a bounded provisioning window (actually stopping advertisement); remove/gate `BEF1` and stop exposing raw `FASTAPI_KEY` on `ABC2` (coordinated with the mobile app per [bluetooth.md](../protocols/bluetooth.md)).

#### 2.8 Guaranteed Crashes in `checkConnection()`, `Microphone`, `Speaker`, Plus Infinite `amixer` Boot Loop
- **Files:** [NetworkDriver.py](../../src/drivers/NetworkDriver.py#L160-L183), [MainController.py](../../src/drivers/MainController.py#L117-L140), [Microphone.py](../../src/drivers/sensors/Microphone.py#L38-L58), [Microphone.py](../../src/drivers/sensors/Microphone.py#L96-L118), [Speaker.py](../../src/drivers/sensors/Speaker.py#L41-L79), [SoundController.py](../../src/drivers/sensors/SoundController.py#L83-L123)
- **Root Cause:**
  - `WiFiManager.checkConnection()` returns `{"message": ..., "success": False}` **without `"internet_access"`** on non-zero `nmcli` exit, crashing `MainController.py:117,130,140` and `NetworkDriver.py:426,436` with `KeyError`.
  - `Microphone.__init__()` (running synchronously in `MainController.__init__`!) and `SoundController.muteMic()` loop `while True: self.alsaSoundCardNum += 1` with **no upper bound**, hanging boot at 100% CPU if USB audio is unplugged.
  - `Microphone._record()` and `Speaker.playClip()` catch PyAudio open errors without returning, then immediately dereference `self.stream` (`AttributeError`), and `Speaker.playClip()` leaks `wave.open()` handles on every clip. Uncaught `CalledProcessError` in `amixer` helpers also crashes `SoundController`.
- **Fix:** Always return `"internet_access": False` in error dicts; bound ALSA card search (`<= 16` or parse `aplay -l`/`arecord -l`) inside `initialize()` (never `__init__`); return immediately on PyAudio open failure; use `with wave.open(...)` and `try/finally` stream teardown; handle `CalledProcessError` gracefully.

---

### High

- **Blocking subprocesses in `BluetoothDriver` asyncio loop (`NetworkDriver.py:46-48,414-430,450-470`):** `initialize()` blocks forever inside `asyncio.run(run_server())` (making `measure()` dead code), and `controlLoop()` runs synchronous `iwlist`/`nmcli` (no timeout) + `socket.connect()` every 10 s, freezing GATT reads/writes. **Fix:** Use `asyncio.create_subprocess_exec` with 10–15 s timeouts and clean cancellation on `stop_event`.
- **Wi-Fi state bugs, `nmcli` CLI option injection & `WiFiSetupSerivce` crashes (`NetworkDriver.py:126-194,242-295`):** `checkConnection()` never resets `isConnectedBool = False` when `nmcli` succeeds without internet, grabs the first active connection (often `lo`/`balena0`) instead of `wlan0`, passes untrusted `ssid`/`password` without `--` and exposes passwords in `/proc/<pid>/cmdline`, writes `self.lastConnectionResult` on the wrong object with a non-JSON-serializable `Exception`, and hits `UnboundLocalError: data` on `JSONDecodeError` in `disconnectFromNetwork`. **Fix:** Query NetworkManager over DBus (already mounted!) or filter `nmcli` to `wlan0` with `--` and safe error returns.
- **Lid-close race drops back-to-back deposits & captures open-lid frames (`MainController.py:174-183,230-275`):** `LID_CLOSED` is cleared only *after* `collectData()` finishes (>10 s later), and `Lid_State` is never re-checked during capture. **Fix:** Clear `LID_CLOSED` before starting `collectData()`, abort/re-trigger if lid opens mid-capture, and coalesce a fresh scan if closed again during collection.
- **Timestamp skew, 1 s filename collisions, RAM-only queue & no upload idempotency (`MainController.py:49,256-274`, `RealsenseCamera.py:130`, `MLX90640.py:173`, `Microphone.py:121`, `helpers/__init__.py:212-230`):** Each process stamps `time()` independently (2–20 s skew, 1 s granularity—can collide without RTC battery or NTP sync), queued scans sit in RAM until `AsyncPublisher` pops them, and `uid` is never sent to the server. **Fix:** Mint one scan timestamp in `MainController`, persist to disk *before* enqueuing, and coordinate an additive `Idempotency-Key`/`scan_uid` header with the server.
- **Unbounded disk growth, orphaned media & unguarded `config.json` boot crash (`MainController.py:49,283-292`, `AsyncPublisher.py:80-124`):** No `shutil.disk_usage()` guard or startup orphan cleanup; non-atomic `config.json` write with unguarded `loadConfig()` causes boot crash-loops on corruption. **Fix:** Add persistent-volume free-space threshold, startup orphan reconciliation, and atomic `config.json` writes with safe fallback defaults.
- **LED flash clobbered mid-capture & broken error LED (`AsyncPublisher.py:129,145-146`, `LEDDriver.py:95`, `helpers/__init__.py:119-126`):** `AsyncPublisher.py:145` omits `.value` on `initialized` (red error LED never triggers); `LEDDriver` clears `CAMERA` within 0.1 s while staying in `LEDMode.CAMERA`, allowing async upload completion to turn off white illumination mid-capture; `checkNetworkConnection()` mutates global `socket.setdefaulttimeout(3)` and hardcodes `8.8.8.8:53`. **Fix:** Fix `.value == 1`, expose active LED mode via shared `Value('i')` (or centralize LED ownership in `MainController`), and use `with socket.create_connection(...)` probing the configured API host.

### Medium & Low (Orchestration / Audio / IPC)

- **Muted `MainController` latches `BluetoothDriver` events (`MainController.py:186-206`):** `if getEvent(...) and not self.isMuted:` only clears events inside the `if`, replaying stale audio alerts in a burst upon unmute. **Fix:** Always clear events regardless of mute state.
- **Python 3.14 `forkserver` freezes `AsyncPublisher.data` (`DriverManager.py:38-43`, `MainController.py:59-69`):** Under Python 3.14's default `forkserver` start method, pickling `AsyncPublisher` at `start()` gives it a frozen dict snapshot missing `BluetoothDriver` and `DriverManager` keys. **Fix:** Pass explicit IPC channels (`Queue`/`Event`/`Value`) instead of a mutating shared dict.
- **`DriverManager.getJSON()` in-place mutation (`DriverManager.py:174-231`, `MainController.py:88-93`):** Mutating `self.jsonDict` in-place races with `Queue` feeder serialization; `MainController.py:88-93` triggers `BME688.CALIBRATE` even if BME688 failed init. **Fix:** Return a fresh dict snapshot and guard calibration on `BME688.initialized == 1`.
- **`AudioTranscriber` hallucination & `SoundController` mute leaks (`AudioTranscriber.py:28-43`, `SoundController.py:185,197`):** `model.transcribe(..., beam_size=5)` omits `vad_filter=True` and `condition_on_previous_text=False`; `WHISPER_CPU_THREADS` parsing crashes on empty/invalid values; cold model load competes with the 25 s init barrier; `startRecording.wav` and retry `itemRequest.wav` play even when muted. **Fix:** Enable VAD + `condition_on_previous_text=False`, validate env vars, load Whisper asynchronously outside the hardware-init barrier, and respect `isMuted` everywhere.
- **Periodic 2-hour capture mismatch & stale `lastTranscription` leak (`main.py:8,15`, `helpers/__init__.py:27-32`, `AsyncPublisher.py:107`):** `TimeHelper.twoHourInterval()` is unused and uses exact `int(time()) % 7200 == 0`; non-lid scans leak `self.lastTranscription` and still trigger voice prompts.
- **Audio device index & `RequestHandler` edge cases (`Microphone.py:28,33`, `Speaker.py:22-23,46`, `helpers/__init__.py:141-198,266-278`, `NetworkDriver.py:54-85`):** Hardcoded PyAudio `device_index = 0` (often HDMI on Pi 5) and mono `channels = 1`; `"https://None:None"` if env vars unset; missing explicit heartbeat timeouts; fragile `/proc/cpuinfo` slice `line[10:26]`; `_parseNetworkList()` prunes by Python `str()` length instead of UTF-8 JSON bytes (512 B BLE limit).
- **1000 Hz busy-polling loops (`main.py:29`, `DriverBase.py:22`, `SoundController.py:37`, `AsyncPublisher.py:81`) & opaque logging (`AsyncPublisher.py:137-140`, `NetworkDriver.py:500-501`):** Replace 1 ms polling with blocking `Event.wait`/`Queue.get`; log HTTP status codes/exceptions cleanly and drop bare `except: pass`; replace deprecated `logging.warn` (`RealsenseCamera.py:165`, `AsyncPublisher.py:138`) with `logging.warning`.

---

## 3. Docker, balenaOS Deployment, CI/CD, Testing & Observability Findings

### Critical

#### 3.1 Dev Branch Overwrites Mutable Production `:latest` Tag With Zero Rollback Provenance
- **Files:** [docker-image.yml](../../.github/workflows/docker-image.yml#L4-L5), [docker-image.yml](../../.github/workflows/docker-image.yml#L49-L59), [docker-compose.yml](../../deploy/docker-compose.yml#L7), [balena.yml](../../deploy/balena.yml#L1-L3)
- **Impact:** Every push to `main` **or** `env_modernization` overwrites `aidanb1409/compostsense_firmware:latest`, which `deploy/docker-compose.yml` pulls mutably. `balena.yml` (`1.1.0`) is disconnected from `pyproject.toml` (`0.2.0`) and image digests.
- **Fix:** Restrict `:latest`/`:stable` to `main`/release tags only; tag dev branches `:dev-<sha>`; publish immutable `sha-<short>` + semver tags via `docker/metadata-action`; pin `deploy/docker-compose.yml` to `@sha256:...` digests; migrate from a personal Docker Hub namespace to an org registry (e.g., `ghcr.io/<org>/...`).

#### 3.2 `UDEV=on` Is a No-Op on `uv:python3.14-bookworm`, Breaking RealSense & USB Audio Hotplug
- **Files:** [docker-compose.yml](../../deploy/docker-compose.yml#L18), [docker-compose.yml](../../deploy/docker-compose.yml#L24-L26), [Dockerfile](../../Dockerfile#L2), [Dockerfile](../../Dockerfile#L79)
- **Impact:** `UDEV=on` only starts `udevd` in `balenalib/*` images. Because `Dockerfile` uses `ghcr.io/astral-sh/uv:python3.14-bookworm` with `ENTRYPOINT []` and never installs/launches `udevd`, USB re-enumeration events after a RealSense D401 or USB audio reset do not propagate into the container. `devices:` only maps `i2c-1` and `spidev0.0`, relying implicitly on `privileged: true` for GPIO, USB, and ALSA.
- **Fix:** Install `udev` and launch `udevd` cleanly under `tini` in a minimal entrypoint (or bind-mount host `/run/udev:/run/udev:ro`) alongside explicit device mappings/cgroup rules for `/dev/bus/usb`, `/dev/snd`, `/dev/gpiochip0`, `/dev/i2c-1`, and `/dev/spidev0.0`.

#### 3.3 Unpinned Supply-Chain Fetches Bypass `uv.lock` (`lg/archive/master.zip` & `rpi-lgpio`)
- **Files:** [Dockerfile](../../Dockerfile#L36-L43), [Dockerfile](../../Dockerfile#L59), [pyproject.toml](../../pyproject.toml#L25-L26)
- **Impact:** `Dockerfile:36` downloads and compiles floating `joan2937/lg/archive/master.zip` as root without commit/checksum pinning; `Dockerfile:59` installs unpinned `rpi-lgpio` outside `uv.lock`, colliding over the `RPi.GPIO` namespace with unused `rpi-gpio>=0.7.1`.
- **Fix:** Pin `lg` to an immutable release tag/commit with `sha256sum -c` (or Debian `liblgpio-dev`/`liblgpio1`); move `rpi-lgpio` into `pyproject.toml` + `uv.lock` (verify `adafruit-blinka` Pi 5 dependency before dropping it) and remove unused `rpi-gpio` and `rpi-ws281x`.

---

### High

- **`buildDocker.sh` copies `$HOME/.aws` into repo root & Docker build context (`buildDocker.sh:3-4`, `.dockerignore`, `.gitignore`):** Neither `.dockerignore` nor `.gitignore` excludes `.aws/` (risking accidental `git add` and sending credentials to the Docker daemon). **Fix:** Delete `buildDocker.sh` and legacy AWS scripts (`diagnostics/aws_setup.sh`, `diagnostics/generate_aws_users.sh`); exclude `.aws/`, `creds/`, and `*.secret` in both `.dockerignore` and `.gitignore`.
- **No PID 1 init, `stop_grace_period`, or container `HEALTHCHECK` (`deploy/docker-compose.yml:6-12`):** Running Python directly as PID 1 without `init: true` prevents zombie reaping and hangs 10 s until `SIGKILL` on stop; dead child workers never trigger `restart: always`. **Fix:** Add `init: true`, `stop_grace_period: 30s`, a parent worker-liveness watchdog, and a `HEALTHCHECK` checking a fresh heartbeat file.
- **Severe single-stage Docker image bloat & duplicated 16.3 MB RealSense `.so` binaries (`Dockerfile:2-76`, `.dockerignore`, `pyproject.toml:20,28`):**
  - Final image ships GCC/make, `swig`, `unzip`, `wget`, `-dev` headers, Debian `python3-pyaudio` (Python 3.11), redundant `ffmpeg` (~150+ MB; `faster-whisper` uses PyAV `av==17.0.1`), full GUI `opencv-python` instead of `opencv-python-headless`, `bme68x` build trees + 32-bit BSEC libs, and uncleaned `/var/lib/apt/lists/*` (with split `apt-get update`/`install`).
  - Identical 16.3 MB RealSense binaries exist in both `dependencies/realsense/` (copied at `L6`, never loaded) and `src/` (`L76`, re-uploaded on every Livepush!). `.dockerignore` fails to exclude `.git/`, `docs/`, `diagnostics/`, `dependencies/`, `src/tests/unit/`.
  - **Fix:** Refactor into a **3-stage Dockerfile** (`model` + `builder` + `python:3.14-slim-bookworm` runtime), deduplicate RealSense `.so` files outside `src/`, switch to `opencv-python-headless`, and harden `.dockerignore`.
- **PR CI runs zero unit tests; `make test` fails; `docker-image.yml` hardcodes one test file (`repository-checks.yml:29-33`, `docker-image.yml:16-25`, `Makefile:32-35`, `pyproject.toml`):** Adding new tests under `src/tests/unit/` is silently ignored by CI (`-p test_transcription.py`), `make test` always fails due to undeclared `pytest`, and drivers have top-level native imports blocking workstation tests. **Fix:** Declare `[dependency-groups] dev = ["pytest>=8.3", "ruff>=0.9"]` in `pyproject.toml`/`uv.lock`, run `make test` on every PR and before Docker push, and lazily import hardware libraries inside `initialize()`.
- **Opaque `cp314` RealSense binaries & sdist-only native builds (`pyproject.toml:6`, `uv.lock:583-668`, `bme68x-.../setup.py:32,64`):** `pyrealsense2.cpython-314-aarch64-linux-gnu.so` has zero build recipe or provenance, locking the repo to Python 3.14 while `pyaudio`/`rpi-gpio`/`rpi-ws281x` lack `cp314` wheels (forcing slow QEMU source builds). **Fix:** Automate a versioned ARM64 build recipe/cached artifact for `librealsense2`/`pyrealsense2`, convert `bme68x` to `pip wheel --no-build-isolation`, and evaluate Python 3.12/3.13 LTS if wheel availability is prioritized.
- **Broken fleet observability, missing `commitID`, and `diagnostics/getLogs.sh` failures (`diagnostics/getLogs.sh:1-30`, `deploy/docker-compose.yml:9,12`, `helpers/__init__.py:109-113,229`):** `getLogs.sh` targets non-existent `docker`/container `binsight-firmware`, leaks `token: $apiKey` via `curl -v`, and references undefined `$HOST`; `commitID` is hardcoded `None`; `tty: true` corrupts log stream framing (drop `tty: true` and set `PYTHONUNBUFFERED=1`).

### Medium & Low (Deployment & Maintainability)

- **Missing balenaOS Supervisor integration, update locks & resource limits (`deploy/docker-compose.yml:14-23`):** Add `io.balena.features.supervisor-api: '1'`, acquire `/tmp/balena/updates.lock` during active scans/uploads/calibration, and configure Pi 5-validated `mem_limit`/`shm_size`/`pids_limit`.
- **CI hygiene & QEMU bottleneck (`docker-image.yml:7-65`, `repository-checks.yml:19,26`):** Add `permissions: contents: read`, pin actions by SHA, drop unused `arm` (32-bit) QEMU platform, build on native `ubuntu-24.04-arm` runners, add PR dry-run builds + Hadolint + Trivy.
- **Dockerfile & Livepush parity (`Dockerfile:21,46,79,85`, `Dockerfile.dev:3,16`):** Add default `CMD`, remove duplicate `ENV UV_TOOL_BIN_DIR`, and commit `deploy/docker-compose.dev.yml`.
- **Doc/tool drift & repo clutter (`hardware-validation.md`, `CONTRIBUTING.md`, `docs/architecture.md`, `tools/validate_repository.py`, `src/main.py:1`, `src/runTest.sh`, `fixlock.txt`, `testFile.txt`, `src/savedState.dat`):** Reconcile `hw` vs `hil` targets, remove stale `whisper.cpp`/`BSEC` build docs and contradictory unit-test docs (`docs/architecture.md:80`), fix `src/main.py` shebang, delete obsolete clutter files, and extend `validate_repository.py` with `README.md` link checks, Bluetooth fixture checks, `deploy/*.yml` YAML validation, and `shellcheck`.

---

## 4. Prioritized Optimization Roadmap

### Phase 1 — Immediate Safety, Crash Prevention & Release Integrity (1–2 Days)
1. **Fix fatal runtime crashes & deadlocks:**
   - Replace `ThreadedDriver.kill()` with `stop_event` + `stop()`, add `SIGTERM` handling in `src/main.py`, and add `init: true` + `stop_grace_period: 30s` in `deploy/docker-compose.yml`.
   - Add `"internet_access": False` to `WiFiManager.checkConnection()` error path; bound ALSA card discovery in `Microphone`/`SoundController`; fix PyAudio open error returns; fix `MainController.py:150-152` + `SoundController.py:171` muted boot deadlock.
   - Wrap `RequestHandler.sendAPIRequest` file opens in `ExitStack` inside `try/except`; fix `AsyncPublisher` `JSONDecodeError` `truncate()`.
2. **Stop production tag corruption & credential leaks:**
   - Stop `env_modernization` from overwriting `:latest` in `docker-image.yml`; publish immutable `sha-<short>` tags and pin `deploy/docker-compose.yml` by digest.
   - Delete `buildDocker.sh`, `diagnostics/aws_setup.sh`, `diagnostics/generate_aws_users.sh`, `fixlock.txt`, `testFile.txt`, `src/savedState.dat`; harden `.dockerignore` and `.gitignore`.
   - Set `PYTHONUNBUFFERED=1`, drop `tty: true`, and inject `FIRMWARE_COMMIT_SHA` into `commitID`.

### Phase 2 — Sensor Calibration, Accuracy & Hardware Resilience (3–5 Days)
1. **Per-device persistent calibration store (`/firmware/data/calibration/`):**
   - Exclude calibration files from cache clears (`_clearCache()`).
   - **NAU7802:** Remove automatic boot-tare; persist `zero_offset` + `calibration_factor` (explicitly in grams) with a ≥1 kg, ≥50-sample guided calibration tool; switch to `NAU7802_LDO_3V0`; add raw I2C error/timeout detection and trimmed-mean filtering; snapshot `weight` once per scan.
   - **BME688:** Eliminate dual-thread `get_bsec_data()` race; patch `bme68xmodule.c` (`heatr_conf.heatr_dur`, `temperature_oversampling`, 4096 B `work_buffer`, exact `state_size` validation, FD/memory cleanup); measure & configure real `temp_offset`; poll within BSEC's ±187.5 ms window; save state atomically every 6–12 h.
   - **RealSense D401 & MLX90640:** Add `try/except` + USB `hardware_reset()` recovery + LED `CAMERA_READY` handshake + warmup frames + calibrated manual WB + `get_depth_scale()`-aware depth rendering; interpolate MLX90640 `-273.15 °C` bad pixels, add `break` on success, catch `(ValueError, RuntimeError, OSError)`, and fix `refresh_rate`.
   - **Shared `/dev/i2c-1` & LidSwitch:** Add cross-process `fcntl.flock` on `/tmp/i2c1.lock`, set `dtparam=i2c_arm_baudrate=400000`, and switch `LidSwitch` to dynamic `pinctrl-rp1` discovery with hardware bias + 100 ms debounce + `wait_edge_events()`.

### Phase 3 — Durable Offline Queue, Worker Supervision & BLE Security (1 Week)
1. **Worker supervision & bounded IPC:** Monitor `proc.is_alive()` in `DriverManager` with backoff restarts; put strict timeouts on all event waits and `conn.poll(timeout)`; always send structured result/error envelopes on pipes; pass explicit IPC primitives instead of mutating `DriverManager.data` (fixing Python 3.14 `forkserver` pickling).
2. **SQLite WAL offline queue:** Replace `cachedData.dat` with `/firmware/data/queue.db` (persist *before* enqueueing; cache Whisper transcription; exponential backoff + dead-lettering; commit ACK before media deletion; add disk free-space guard and startup orphan cleanup). Re-enable TLS verification (`verify=True` with optional CA bundle).
3. **BLE & Wi-Fi hardening:** Persist provisioned API credentials in a `0600` file reloaded by `AsyncPublisher`; move NetworkManager operations to DBus (or bounded async subprocesses with `--`); enforce BLE pairing/encryption and time-bounded advertising; lock down `ABC2`/`BEF1` in coordination with the mobile app.

### Phase 4 — Lean Docker/balenaOS Packaging, CI Testing & Fleet Observability (1 Week)
1. **3-stage Docker build & USB hotplug:** Split into `model` + `builder` + `python:3.14-slim-bookworm` runtime (dropping compilers, `ffmpeg`, `python3-pyaudio`, duplicate RealSense `.so`s, switching to `opencv-python-headless`); pin `lg` with checksum and move `rpi-lgpio` into `uv.lock`; wire real `udevd` or `/run/udev` + explicit device mappings; enable `io.balena.features.supervisor-api: '1'` and `/tmp/balena/updates.lock` + memory/PID limits.
2. **Automated CI & mockable unit tests:** Declare `pytest` + `ruff` in `[dependency-groups] dev` so `make test` runs on every PR and before push; move hardware imports into `initialize()` and expand workstation tests across `MainController`, `DriverManager`, `RequestHandler`, `NetworkDriver`, and sensor error paths; migrate ARM64 builds to native `ubuntu-24.04-arm` runners.
3. **Fleet observability:** Standardize structured JSON/key-value stdout logging (with `scan_uid`, `commitID`, worker name, HTTP status, and secret redaction) captured by balenaOS journald; emit periodic device health telemetry (worker liveness, sensor init/calibration/staleness flags, queue depth, `/firmware/data` free MB); add a Docker `HEALTHCHECK` tied to the parent watchdog.

---

## 5. Cross-Repository Contract & Rollback Considerations

> [!IMPORTANT]
> Per repository invariants, firmware, server, mobile app, and fleet versions do **not** deploy atomically. The following recommended changes affect cross-repo contracts or persistent data and require additive/staged rollouts:
> - **Server API (`docs/protocols/scan-upload.md`):** Adding `iaq_accuracy`, sensor health bitmasks, `Idempotency-Key`/`scan_uid`, unified scan timestamps, or binary/decimated `.ply` must be additive and backward-compatible with the server parser.
> - **Mobile App (`docs/protocols/bluetooth.md`):** Removing raw `FASTAPI_KEY` reads on `ABC2`, gating `BEF1`, or requiring BLE pairing/bonding must be coordinated with a mobile app release.
> - **Persistent Data (`/firmware/data/`):** Migrating `cachedData.dat` → `queue.db` and relocating `bme688_state.txt` / NAU7802 calibration to `/firmware/data/calibration/` must include one-way idempotent startup migration that preserves all queued offline scans and existing BSEC state, plus safe fallback on firmware rollback.
