# Firmware Architecture

## Purpose and runtime

The firmware runs on Raspberry Pi 5 devices inside a privileged ARM64 Balena container. It collects sensor and media data when the lid closes, provides Bluetooth-based setup and local feedback, retains uploads while offline, and sends multipart scans to the Smart Compost Bin server.

The current application is Python 3.14 managed by `uv`. Native components include Intel RealSense (`librealsense2`/`pyrealsense2`), Bosch BSEC/BME68x, Raspberry Pi GPIO/I2C/SPI libraries (`gpiod`, `lgpio`), and ONNX Runtime (`onnxruntime` + pure-Python `onnx-asr` running NVIDIA Parakeet-TDT-0.6B-v3 and Silero VAD; see [ADR 0003](adr/0003-parakeet-tdt-onnx-asr.md)). Image encoding uses `numpy` and `Pillow` (no OpenCV), and 3D PLY point-cloud export uses `trimesh`.

## Current process topology

```text
main.py
└── MainController
    ├── WiFiManager (main process)
    ├── DriverManager
    │   ├── LEDDriver process
    │   ├── NAU7802 process
    │   ├── BME688 process
    │   ├── MLX90640 process ──pipe──┐
    │   ├── Realsense process ──pipe┤
    │   ├── SoundController process ──queue──┘
    │   ├── AsyncPublisher process ←─queues (pretranscribe + publish)
    │   └── BluetoothDriver process
    └── callback loop
```

`DriverManager` wraps each driver in a `multiprocessing.Process`. Sensor values use `multiprocessing.Value`; events use `multiprocessing.Event`; generated visual/spatial filenames return through pipes; in-memory speech audio returns from `SoundController` through a `multiprocessing.Queue` (avoiding kernel pipe buffer deadlocks and zeroing disk writes); complete scan packets enter a queue consumed by `AsyncPublisher`.

The names `ThreadedDriver` and `proccessList` are historical: these workers are processes, not threads.

## Responsibilities

| Component | Current responsibility |
| --- | --- |
| `src/main.py` | Changes to the source directory, starts the controller, and polls callbacks. |
| `MainController` | Creates drivers, performs startup/tare behavior, coordinates a scan, calculates weight delta, and queues the payload. |
| `DriverManager` | Creates shared data/events, starts workers, exposes events, and serializes the nested state into JSON-compatible values. |
| Sensor drivers | Initialize hardware, update shared values, react to capture/control events, and write media under the persistent data directory. |
| `AsyncPublisher` | Coordinates local ONNX Parakeet-TDT-0.6B-v3 + Silero VAD transcription (including pre-transcription during load-cell settling), `OfflineScanQueue` delivery, upload retries, and post-acknowledgement media cleanup. |
| `OfflineScanQueue` (`src/helpers/scan_queue.py`) | Persists pending and dead-lettered scan records in SQLite WAL (`/firmware/data/queue.db`) and tracks in-memory exponential backoff, queue rotation, and auth-blocked state. |
| `WiFiManager` and `BluetoothDriver` | Call NetworkManager commands, advertise GATT services, accept setup values, and report connection state. |
| `RequestHandler` | Builds the server URL, reads or lazily self-enrolls API credentials via `DeviceKeyManager`, creates the multipart request, and sends heartbeat/upload requests. |
| `DeviceKeyManager` | Resolves `FASTAPI_KEY` from the environment or `/firmware/data/api_credentials.json`, or performs one-time TLS-verified self-enrollment against `/api/auth/enroll` using `BALENA_DEVICE_UUID` and `BALENA_API_KEY` under an inter-process lock. |
| `BalenaTagReporter` | Stateless module API (`set_tag`, `clear_tag`, `write_tag`, `read_tag`) over `httpx` Pine v7 REST. `set_tag`/`clear_tag` coalesce per key on a lazy per-PID daemon thread with bounded retries and exit when idle, never blocking or raising into callers. |

## Scan flow

1. A lid-close event reaches the controller.
2. In-memory audio recording (`SoundController` + live Silero VAD) and the two camera capture events start concurrently.
3. The controller waits for all capture events to clear, receives the in-memory mono `float32` waveform from `soundControllerQueue`, and receives the four visual/spatial filenames through pipes.
4. Immediately after camera validation, if non-empty speech audio was captured, the controller dispatches `(uid, audio, sample_rate)` on `pretranscribeQueue` so local ASR overlaps the 6-second load-cell debounce (silent captures skip ASR completely). The controller then snapshots shared sensor data and queues the 4-file packet on `publisherQueue` with the same UUID.
5. `AsyncPublisher` (running at `nice +10`) sweeps any persisted legacy speech `.wav` files on startup, persists the 4-file scan record and transcription text into `../data/queue.db` via `OfflineScanQueue`, retries transient ASR errors strictly in memory (degrading gracefully to `""` on exhaustion or restart), and uploads only the four visual/spatial files plus JSON metadata (including `transcription`).
6. On the API's success response, `OfflineScanQueue` commits removal before local visual/spatial media files are deleted. Retryable and auth-blocked failures remain queued with in-memory exponential backoff; terminal 4xx/missing-file failures are dead-lettered without deleting media.

The exact external contract is documented in [the scan upload protocol](protocols/scan-upload.md) and [ADR 0004](adr/0004-remove-speech-audio-upload.md).

## BME688 calibration tags

The BME688 process publishes `BME688_CALIBRATED_STATE` with the values `UNHEALTHY`, `CALIBRATING`, and `CALIBRATED`. The value is the latest reported state, not an event history and not a heartbeat.

While a device is uncalibrated or actively calibrating (`is_calibrating or not has_valid_calibration`), the driver also publishes `BME688_IAQ_ACCURACY` (`"0"`–`"3"`) on changes (with duplicate suppression in `BalenaTagReporter`). Once the device reaches `CALIBRATED` (either on calibrated startup, after 24-hour calibration completes, or when an interrupted re-calibration falls back to a prior valid curve) or if initialization fails, the driver removes `BME688_IAQ_ACCURACY` so calibrated bins do zero accuracy API writes.

| Condition | Tag value |
| --- | --- |
| Sensor initialization fails | `UNHEALTHY` |
| Sensor initializes without a valid saved calibration | `UNHEALTHY` |
| Calibration is actively running | `CALIBRATING` |
| Saved calibration loads and initialization completes | `CALIBRATED` |
| Calibration completes and its state is saved | `CALIBRATED` |
| Calibration fails or is stopped | `CALIBRATED` when a valid prior calibration remains, otherwise `UNHEALTHY` |

Reporting uses module-level `set_tag()` / `clear_tag()` calls in `BalenaTagReporter` over `httpx` Pine v7 REST (handling both `BME688_CALIBRATED_STATE` and `BME688_IAQ_ACCURACY`). A single lazy per-PID daemon thread coalesces updates per key, closes its HTTP client between retries, retries failures across a bounded ~8-minute window, and exits when idle, never blocking measurement or calibration. Temporary measurement errors and openBalena connection failures leave the tag unchanged. Reporting is disabled with a single per-process warning when configuration is missing. See [ADR 0002](adr/0002-bme688-calibration-device-tag.md).

`MainController` still requests calibration when the driver reports no valid curve, and a run still completes only after at least 24 hours and IAQ accuracy 3.

## Runtime files and configuration

- `/firmware/src` is the container working directory.
- `/firmware/data` is the Balena persistent volume; source-relative code refers to it as `../data`.
- `FASTAPI_KEY`, `ENDPOINT`, and `PORT` configure API access.
- `BALENA_API_URL`, `BALENA_API_KEY`, and `BALENA_DEVICE_UUID` configure calibration tag reporting. All three must be present; otherwise reporting is disabled with one warning. `BALENA_API_KEY` is a secret and must be injected from the fleet, never committed. `BALENA_API_URL` accepts either a full API address or a bare host.
- `CalibrationDetails.json` supplies the legacy fallback NAU7802 calibration factor when neither `/firmware/data/calibration/nau7802.json` nor `NAU7802_*` environment variables are present.
- `/firmware/data/calibration/nau7802.json` stores per-device NAU7802 calibration (`calibration_factor`, `zero_offset`, `gain`, `ldo_volts`, `sample_rate_sps`), written atomically via `helpers.atomic_io.atomic_write_text` and protected from `DebugService` cache clearing.
- `/tmp/i2c1.lock` (`helpers.i2c_lock.I2CBusLock`) serializes cross-process `/dev/i2c-1` wire transfers across `BME688` (unlocked across the 140–320 ms forced-mode heater dwell via split `trigger_bsec_measurement`/`finish_bsec_measurement`), `NAU7802`, `MLX90640` (per-transfer `LockedI2C`), and `src/tools/calibrate_load_cell.py`.
- `/firmware/data/bme688_state.txt` stores BME688/BSEC calibration state (protected from `DebugService` cache clearing). Calibration completions, 6-hour periodic checkpoints (once calibrated and `iaq_accuracy >= 2`), and clean-shutdown checkpoints are flushed with `fsync` to a temporary file in the same directory and moved into place atomically, so a failed write leaves the previous valid curve readable.
- `BME688_TEMP_OFFSET` optionally configures an enclosure self-heating offset (°C, default `0.0`) passed to BSEC via `set_temp_offset()`.
- `/firmware/data/config.json` stores the muted preference.
- `/firmware/data/queue.db` (SQLite WAL mode) stores the offline scan queue and dead-lettered records.
- `/firmware/data/api_credentials.json` (`0600`) stores the device's self-enrolled or BLE-configured FastAPI key across restarts and worker processes (protected from `DebugService` cache clearing).

`FASTAPI_KEY` environment variables still take precedence when present for backwards compatibility. When unset, `DeviceKeyManager` coordinates one-time enrollment across `AsyncPublisher` and `BluetoothDriver` using `/firmware/data/api_credentials.lock`.

## Packaging and deployment

- `pyproject.toml` and `uv.lock` define the Python environment used by the current Docker build (with Raspberry Pi `rpi-lgpio` locked under the optional `pi` extra).
- The 3-stage `Dockerfile` downloads pinned `int8` NVIDIA Parakeet-TDT-0.6B-v3 and Silero VAD ONNX artifacts on `$BUILDPLATFORM` (`model` stage), compiles pinned `lgpio`, the vendored BME68x/BSEC wheel, and the locked Python venv (`builder` stage), and assembles a `python:3.14-slim-bookworm` runtime image (`runtime` stage) with `librealsense2.so.2.57` in `/usr/local/lib`, `pyrealsense2` in `site-packages`, and runtime-only apt libraries.
- `.github/workflows/docker-image.yml` cross-builds `linux/arm64` and publishes a Docker image.
- `deploy/docker-compose.yml` runs that image with host networking, DBus, the `balena-api` feature label, persistent storage, device mappings, and privileged access.
- `deploy/balena.yml` contains separate application metadata.

See [the deployment runbook](runbooks/deployment.md) before touching images or the fleet.

## Test boundaries

Files under `src/tests/unit/` are intended to be workstation tests with fake dependencies. The other Python files under `src/tests/` are manual device scripts and may access hardware, NetworkManager, Bluetooth, audio, or a configured API.

The current unit tests use pytest-style functions, and pytest is declared as a development dependency. `make test` runs them with `src` on `PYTHONPATH`.

`src/tests/unit/sensors/bme688_test.py` and `src/tests/unit/drivers/balena_tag_reporter_test.py` replace the native BSEC extension and openBalena HTTP transport (`httpx.MockTransport`) with recording doubles, so no workstation test imports hardware or contacts a live API.

## Third-party and generated content

The following paths are not first-party firmware architecture:

- `BSEC/`
- `bme68x-python-library-bsec2.6.1.0/`
- `whisper.cpp/`
- `dependencies/`
- committed `.so`, `.a`, `.bin`, and build artifacts

They are excluded from routine `rg` searches by `.rgignore`. Search them with `rg --no-ignore` only when a task explicitly concerns their provenance, build, licensing, or integration.

