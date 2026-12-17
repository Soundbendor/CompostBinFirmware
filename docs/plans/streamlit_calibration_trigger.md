# Streamlit-Triggered & Voice-Guided Load Cell Calibration Plan

This plan defines a zero-CLI, hands-only load cell calibration workflow for manufacturing engineers. An operator triggers calibration from the Google-OIDC-protected Streamlit console (`bins.compostsense.com`), while the bin guides weight placement using offline voice prompts, RGBW LED cues, and [LidSwitch.py](../../src/drivers/sensors/LidSwitch.py) open/close transitions—requiring no SSH, keyboard, or `stdout` log access.

It builds directly on the first-party `smbus2` chip driver ([nau7802_chip.py](../../src/drivers/sensors/nau7802_chip.py)), cross-process `/tmp/i2c1.lock` bus lock, trimmed-mean filter ([NAU7802.py](../../src/drivers/sensors/NAU7802.py)), and persistent `/firmware/data/calibration/nau7802.json` store ([nau7802_calibration.py](../../src/helpers/nau7802_calibration.py)) already implemented from [load_cell_migration.md](load_cell_migration.md).

> [!IMPORTANT]
> **Cross-Repository & Fleet Deployment Scope**
> - **`CompostBinFirmware` (`ghcr.io/soundbendor/compostsense_firmware:latest`):** `NAU7802` child-process IPC (`raw_stddev`, `APPLY_GAIN`, `RELOAD_CALIBRATION`), `LEDDriver` cyan/purple modes, `SoundController` mute-independent calibration prompts, non-blocking `CalibrationCoordinator` + `MainController.startingWeight` re-seed, daemon command poller thread, `BalenaTagReporter` (`NAU7802_CALIBRATED_STATE`, `NAU7802_CAL_BACKUP`), and `media/cal_*.wav` assets.
> - **`CompostBinServer` (`ghcr.io/soundbendor/compostsense_api:latest` & `ghcr.io/soundbendor/compostsense_web:latest`):**
>   - **FastAPI (Python 3.10, Pydantic 2.7, PyMongo 4.6):** MongoDB collections `compost_bin_dev.device_calibration_sessions` and `compost_bin_dev.device_command_polls` inside `MongoDriver` (`CompostBinServer/src/core/database/db_driver.py`), principal-aware device auth + dedicated admin auth (`CompostBinServer/src/core/security.py`), device/admin calibration routes, and `NAU7802_CALIBRATED_STATE` enrichment in `BalenaFleetDirectory` (`CompostBinServer/src/services/balena_fleet.py`) and `GET /api/fleet_summary`.
>   - **Streamlit (Python 3.12, `streamlit[auth]>=1.52.0,<2.0.0`):** Fourth top-level view `"Scale Calibration"` in `CompostBinServer/streamlit/streamlit.py` (`st.segmented_control`) and `CompostBinServer/streamlit/views/scale_calibration.py`, using native components only (no `unsafe_allow_html` or `st.audio`).
> - **`infrastructure/` (GitOps-Lite for `hetzner` & `lxc-compost`):** Mount the existing `streamlitAPIKey` Docker secret into `fastapi` in `infrastructure/truenas-lxc/stacks/compost-bin-server/compose.yaml` (and dev `CompostBinServer/compose.yaml`) for admin-scoped auth without new host secret files, block public `/api/admin/` requests on `binapi.aidanbeery.com` in `infrastructure/hetzner/nginx.conf`, and verify `fastapi` -> `api.compostsense.com` reachability on `lxc-compost`.
> - **Unchanged contracts:** `POST /api/scan` multipart schema ([scan-upload.md](../protocols/scan-upload.md)), `GET /api/get_image_info` legacy fields consumed by `smart-bin-app`, and BLE GATT UUIDs ([bluetooth.md](../protocols/bluetooth.md)).
> - **Staged rollout:** Deploy additive `CompostBinServer` images and `infrastructure/` updates first (`deploy-hetzner`, `deploy-lxc`, `update-lxc`), then deploy the `CompostBinFirmware` image with `media/cal_*.wav`.

---

## 1. End-to-End Architecture & Security Topology

```mermaid
sequenceDiagram
    participant Eng as Manufacturing Engineer (Google OIDC)
    participant ST as Streamlit (bins.compostsense.com)
    participant API as FastAPI (lxc-compost :8001 / mongoNetwork :80)
    participant DB as MongoDB (compost_bin_dev)
    participant Bin as Pi 5 Firmware (MainController + NAU7802)
    participant OB as openBalena API (api.compostsense.com)

    Eng->>ST: Sign in via Google OIDC -> Select Bin + Mode -> Click Start
    ST->>API: POST http://fastapi/api/admin/devices/{device_id}/calibration (token: streamlitAPIKey, triggered_by: email)
    API->>DB: Insert device_calibration_sessions (state: PENDING, is_active: true)
    API-->>ST: 201 {session_id, state: "PENDING"}

    loop Idle Poll (every 10s via binapi.aidanbeery.com, TLS verify=True)
        Bin->>API: GET /api/device/commands/pending?deviceID={serial} (token: FASTAPI_KEY)
    end
    API->>DB: Upsert device_command_polls + PENDING -> DISPATCHED
    API-->>Bin: {calibration_command: {session_id, action, mass_g: 2000, gain: 64}}

    Note over Bin: Clear stale LidSwitch events, lock /tmp/balena/updates.lock, suspend collectData()
    Bin->>API: POST /api/device/calibration/{session_id}/status (WAIT_EMPTY_CONFIRM)
    Bin->>Eng: Cyan LED + Voice: "Scale calibration started. Please open the lid..."
    Eng->>Bin: Opens lid -> verifies empty liner -> closes lid (LidSwitch)

    Bin->>API: POST .../status (MEASURING_ZERO)
    Bin->>Eng: Spinning Yellow LED + Voice: "Measuring. Please do not touch the bin."
    Bin->>API: POST .../status (WAIT_WEIGHT, zero_offset)
    Bin->>Eng: Purple LED + Voice: "Zero complete. Please open the lid, place the two kilogram..."
    Eng->>Bin: Opens lid -> places 2000g weight -> closes lid

    Bin->>API: POST .../status (MEASURING_SPAN)
    Bin->>API: POST .../status (WAIT_REMOVE_WEIGHT, calibration_factor)
    Bin->>Eng: Cyan LED + Voice: "Measurement complete. Please open the lid, remove..."
    Eng->>Bin: Opens lid -> removes weight -> closes lid

    Bin->>API: POST .../status (VERIFYING_ZERO)
    Note over Bin: Verify |return_to_zero| <= 3.0g -> Atomic write nau7802.json -> NAU7802.RELOAD_CALIBRATION -> Re-seed startingWeight
    Bin->>OB: Set tags NAU7802_CALIBRATED_STATE=CALIBRATED & NAU7802_CAL_BACKUP={...}
    Bin->>API: POST .../status (COMPLETED, is_active: false, all QC metrics)
    Bin->>Eng: Solid Green LED (5s) + Voice: "Calibration complete. The bin is ready."
    ST-->>Eng: Live green Pass card + Fleet QC CSV row
```

### 1.1 Authentication & Device-Identity Boundaries
Auditing `CompostBinServer` and `infrastructure/` surfaced two security boundaries that the implementation must enforce:

1. **Separate Admin Scope from Device `FASTAPI_KEY`s:**
   - During household BLE Wi-Fi setup, characteristic `ABC2` transmits the bin's `FASTAPI_KEY` to `smart-bin-app` over unauthenticated BLE. Meanwhile, `https://binapi.aidanbeery.com` is publicly routed through Cloudflare and Hetzner Nginx to `fastapi` (`10.8.0.2:8001`).
   - If `/api/admin/*` used `security.validate_request` as-is, any device or mobile app holding a `FASTAPI_KEY` could trigger or cancel calibrations across the fleet.
   - **Defense-in-depth:**
     1. **Network boundary (`infrastructure/hetzner/nginx.conf`):** Reject `/api/admin/` on the public `binapi.aidanbeery.com` vhost (`location ^~ /api/admin/ { return 403; }`). Streamlit never traverses `binapi.aidanbeery.com`; `CompostBinServer/streamlit/api_driver.py` calls `http://fastapi/api` over the private `mongoNetwork` Docker bridge on `lxc-compost`.
     2. **Application boundary (`CompostBinServer/src/core/security.py`):** Gate all `/api/admin/*` routes with `validate_admin_request`, which accepts only Streamlit's dedicated key (`/run/secrets/streamlitAPIKey`) or explicit `ADMIN_API_KEYS`—returning `403 Forbidden` for per-device MongoDB `api_keys` (`scope: "device"`) and legacy `DEVICE_API_KEYS`.
     3. **Operator attribution (`CompostBinServer/streamlit/auth.py`):** `bins.compostsense.com` already enforces fail-closed Google OIDC (`require_authenticated_user()`). Streamlit forwards the signed-in operator's `email` as `triggered_by` when starting or cancelling a calibration session.

2. **Explicit `deviceID` Binding Across Enrolled and Static-Key Bins:**
   - Devices enrolled via [DeviceKeyManager.py](../../src/drivers/DeviceKeyManager.py) (`POST /api/auth/enroll`) authenticate against hashed records in `compost_bin_dev.api_keys` containing `{deviceID, balena_uuid, scope: "device"}`. Legacy bins configured via fleet/device environment variables authenticate against the unmapped comma-separated `API_KEYS` list in `/run/secrets/fastAPIConfig`.
   - Device endpoints (`GET /api/device/commands/pending?deviceID=<serial>` and `POST /api/device/calibration/{session_id}/status`) therefore require `deviceID`.
   - `validate_device_request` resolves an `AuthPrincipal`: when authenticated via a MongoDB per-device key, FastAPI enforces `principal.device_id == deviceID` (`403 Forbidden` on mismatch) so one device token can never claim or mutate another bin's calibration session; when authenticated via a legacy static fallback key, FastAPI trusts the validated `deviceID` parameter.

---

## 2. TTS Voice Prompt Generation (`media/cal_*.wav`)

### Audio Hardware Constraints
Inspection of [Speaker.py](../../src/drivers/sensors/Speaker.py#L22-L50) and existing clips ([closeLidToTare.wav](../../media/closeLidToTare.wav), [itemRequest.wav](../../media/itemRequest.wav)) establishes the required format:
- **Encoding:** WAV (`RIFF`), **mono (`1 ch`)**, **16-bit signed PCM (`pcm_s16le`)**, **`44,100 Hz`** sample rate.
- **Voice & style:** Calm American English male neural voice using short *"Please..."* instructions (~1.5–4.0 s per clip).
- **Packaging:** Pre-generated on a workstation and committed under `media/` (~1.2 MB total for 9 clips) so the Pi 5 container requires zero runtime TTS packages, network calls, or API keys.

### Generator Tool (`tools/generate_calibration_prompts.py`)
Add a standalone workstation script (invoked via `uv run` / `uvx` + `/usr/bin/ffmpeg`) supporting three interchangeable backends:
1. **`edge-tts` *(Zero-API-key default — works immediately via `uvx edge-tts`)*:** Uses Microsoft neural voices (`en-US-GuyNeural` or `en-US-ChristopherNeural`), normalized with `ffmpeg -ar 44100 -ac 1 -sample_fmt s16`.
2. **`elevenlabs` *(Optional `--provider elevenlabs`)*:** Calls ElevenLabs `POST /v1/text-to-speech/{voice_id}` using `ELEVENLABS_API_KEY`.
3. **`google` *(Optional `--provider google`)*:** Calls Google Cloud Text-to-Speech (`en-US-Neural2-D` / `en-US-Journey-D`) when `GOOGLE_APPLICATION_CREDENTIALS` or `GOOGLE_TTS_API_KEY` is provided.

### Planned Audio Clips

| Prompt ID | Filename | Spoken Script | Triggered State |
| :---: | :--- | :--- | :--- |
| `1` | `media/calStartEmpty.wav` | *"Scale calibration started. Please open the lid, make sure the bin is empty, and close the lid."* | `WAIT_EMPTY_CONFIRM` (Full & Tare-only) |
| `2` | `media/calMeasuring.wav` | *"Measuring. Please do not touch the bin."* | `MEASURING_ZERO` / `MEASURING_SPAN` / `VERIFYING_ZERO` |
| `3` | `media/calPlaceWeight.wav` | *"Zero complete. Please open the lid, place the calibration weight in the center, and close the lid."* | `WAIT_WEIGHT` |
| `4` | `media/calWeightMissing.wav` | *"Calibration weight not detected. Please open the lid, place the calibration weight inside, and close the lid."* | Span delta `< 200 g` recovery |
| `5` | `media/calRemoveWeight.wav` | *"Measurement complete. Please open the lid, remove the calibration weight, and close the lid."* | `WAIT_REMOVE_WEIGHT` |
| `6` | `media/calSuccess.wav` | *"Calibration complete. The bin is ready."* | `COMPLETED` |
| `7` | `media/calFailZeroReturn.wav` | *"Calibration failed. The scale did not return to zero. Please check the liner and lid for rubbing."* | `FAILED` (`\|rtz\| > 3.0 g`) |
| `8` | `media/calFailSensor.wav` | *"Calibration failed due to a load cell error. Please check the sensor connection."* | `FAILED` (I2C / saturation / polarity / bounds) |
| `9` | `media/calCancelled.wav` | *"Calibration cancelled. Previous settings were kept."* | `CANCELLED` / 5-min timeout |

*(Note: Clip `3` uses mass-agnostic wording so 2 kg and 5 kg certified test weights share one committed prompt set while Streamlit displays the exact gram target.)*

---

## 3. Firmware Changes (`CompostBinFirmware`)

### 3.1 Single-Owner Child-Process IPC in `NAU7802`
[NAU7802.py](../../src/drivers/sensors/NAU7802.py) already owns `NAU7802Chip` inside its child `DriverManager` process under `I2CBusLock("/tmp/i2c1.lock")`. Keep all `/dev/i2c-1` register traffic inside `NAU7802` rather than opening a second `SMBus` in `MainController`:
- **Extend `NAU7802.createDataDict()`:**
  - `raw_stddev`: `Value("d", 0.0)` — population standard deviation of `ScaleFilter` in raw ADC counts. On an uncalibrated bin booting with [CalibrationDetails.json](../../src/CalibrationDetails.json) (`LEGACY_FALLBACK_GAIN = 16`), evaluating settling in raw counts against theoretical counts-per-gram prevents a placeholder factor from distorting Step 1 settling.
  - `active_gain`: `Value("i", 0)` — current PGA gain configured on the chip.
  - `requested_gain`: `Value("i", 64)` — target PGA gain requested by `CalibrationCoordinator`.
  - `cal_cmd_ack` / `cal_cmd_error`: `Value("i", 0)` — completion and fault status for gain/reload operations.
- **Add `APPLY_GAIN` and `RELOAD_CALIBRATION` events to `NAU7802`:**
  - `APPLY_GAIN`: Re-initializes the chip at `requested_gain` (`LDO = 3.0 V`, `SPS = 10`, `CALMOD_INTERNAL`, 5-sample flush) and clears `ScaleFilter` in memory without modifying `nau7802.json`. Used at calibration start (and to restore prior gain on cancel/failure).
  - `RELOAD_CALIBRATION`: Calls `resolve_calibration()` after `CalibrationCoordinator` atomically writes `/firmware/data/calibration/nau7802.json`, reconfigures chip gain if needed, clears `ScaleFilter`, and seeds the new window without restarting the container.

### 3.2 Visual & Audio Cues (`LEDDriver` & `SoundController`)
- **[LEDDriver.py](../../src/drivers/sensors/LEDDriver.py):** Strip order is `neopixel.GRBW`, accepting `(R, G, B, W)` tuples. Add two modes and matching events alongside `PROCESSING` (spinning amber), `DONE` (solid green), and `ERROR` (solid red):
  - `CAL_WAIT_EMPTY` — breathing/pulsing **Cyan** `(0, 180, 255, 0)` (identify target bin / confirm empty / remove weight).
  - `CAL_WAIT_WEIGHT` — breathing/pulsing **Purple** `(180, 0, 255, 0)` (place reference weight).
- **[SoundController.py](../../src/drivers/sensors/SoundController.py):** `SoundController.playClip()` already wraps every playback in ALSA `unmuteSpeaker()` and `muteSpeaker()`; `self.isMuted` only gates normal operational branches in `measure()`. Add `cal_prompt_id = Value("i", 0)` in `createDataDict()` plus event `PLAY_CAL_PROMPT` so calibration prompts call `self.playClip()` unconditionally without mutating `self.isMuted` or `../data/config.json`.

### 3.3 Non-Blocking `CalibrationCoordinator` (`src/drivers/CalibrationCoordinator.py`)
Driven on every [MainController.py](../../src/drivers/MainController.py) loop tick (~50 ms) using [LidSwitch.py](../../src/drivers/sensors/LidSwitch.py):
- **Stale `LidSwitch` event hygiene & physical confirmation gate:**
  - Because `MainController.handleCallbacks()` currently consumes `LidSwitch.LID_CLOSED` without clearing `LidSwitch.LID_OPENED`, `CalibrationCoordinator.start()` explicitly clears both `LidSwitch.LID_OPENED` and `LidSwitch.LID_CLOSED` and snapshots `LidSwitch.data["Lid_State"]`.
  - Requires a fresh physical `OPEN -> CLOSED` transition after remote trigger before zeroing—visually identifying the selected bin on a multi-bin bench and preventing accidental remote overwrites on deployed household bins.
- **Scan suppression:** While `calibration_coordinator.is_active` is `True`, `MainController.handleCallbacks()` routes lid events exclusively to `CalibrationCoordinator` and skips `collectData()`, so calibration lid closures never trigger cameras, microphone ASR, or `/api/scan` uploads.
- **Post-calibration `startingWeight` re-seed:** When a session completes (`calibrate_two_point` or `tare_only`) and `NAU7802.RELOAD_CALIBRATION` settles, `MainController` updates `self.startingWeight` and `self._lastCapturedWeight` to the new settled reading (`~0.0 g`). Without this re-seed, a bin booting with an uncalibrated dead-load offset would report a large negative `weight_delta` on its first real compost deposit.
- **Forgiving error recovery:**
  - Opening the lid mid-measurement (`MEASURING_ZERO`, `MEASURING_SPAN`, `VERIFYING_ZERO`) discards partial samples and waits cleanly for the next `LID_CLOSED`.
  - Closing the lid in `WAIT_WEIGHT` without placing the weight (raw count delta `< 200 g` equivalent) plays `calWeightMissing.wav` and re-arms `WAIT_WEIGHT` rather than aborting.
  - Sanity checks fail fast (`calFailSensor.wav`) on `healthy == 0`, rail saturation, non-positive `calibration_factor` (reversed load-cell leads), or factor outside `±25%` of expected cell/gain sensitivity, and fail (`calFailZeroReturn.wav`) if `|return_to_zero_error_g| > 3.0 g`.
  - A 5-minute inactivity timeout or server `"cancel_requested": true` plays `calCancelled.wav`, restores the prior gain/calibration via `NAU7802.APPLY_GAIN` / `RELOAD_CALIBRATION`, and resumes normal operation.
- **balenaOS update lock:** Best-effort exclusive `fcntl.flock` on `/tmp/balena/updates.lock` (when `/tmp/balena` is present in the container, without requiring `io.balena.features.supervisor-api` changes in [docker-compose.yml](../../deploy/docker-compose.yml)) so an OTA release cannot terminate the container mid-calibration.

### 3.4 Background Command Poller & OpenBalena Backup Tags
- **Parent-process `CommandPoller` (`src/drivers/CommandPoller.py` + [helpers/\_\_init\_\_.py](../../src/helpers/__init__.py)):**
  - [AsyncPublisher.py](../../src/drivers/sensors/AsyncPublisher.py) runs in a separate `multiprocessing` worker that makes zero HTTP requests while idle and blocks on CPU-bound ONNX transcription or multipart uploads when busy. Run `CommandPoller` as a lightweight daemon `threading.Thread` inside the `MainController` parent process, communicating with `CalibrationCoordinator` over thread-safe `queue.Queue` instances and sharing [DeviceKeyManager.py](../../src/drivers/DeviceKeyManager.py) (which already coordinates `/firmware/data/api_credentials.json` across processes with `fcntl.flock`).
  - Poll `GET /api/device/commands/pending?deviceID=<serial>` every **`10 s`** when idle using a persistent `httpx.Client(verify=True, timeout=5.0)` (injectable `client_factory` for unit tests; honors standard `SSL_CERT_FILE` in local self-signed dev environments, and works out-of-the-box against Cloudflare's public edge cert on `https://binapi.aidanbeery.com:443`).
  - Apply exponential backoff up to `60 s` on network errors, treat `404` as a no-op during staged server rollouts, and deduplicate `session_id` locally so the server can safely re-deliver an unacknowledged `DISPATCHED` command if a Wi-Fi response packet is lost.
  - Send state transitions immediately to `POST /api/device/calibration/{session_id}/status` and propagate `"cancel_requested": true` back to `CalibrationCoordinator`.
- **OpenBalena tag mirroring ([BalenaTagReporter.py](../../src/drivers/BalenaTagReporter.py) & [nau7802_calibration.py](../../src/helpers/nau7802_calibration.py)):**
  - Publish `NAU7802_CALIBRATED_STATE` (`UNCALIBRATED`, `CALIBRATING`, `CALIBRATED`, `TARE_ONLY`, `UNHEALTHY`) and `NAU7802_CAL_BACKUP` (compact JSON `{"f":...,"z":...,"g":64,"ldo":3.0,"sps":10,"ts":"..."}`, `< 120` chars). Device tags update OpenBalena metadata without triggering `balenaSupervisor` container restarts (unlike device environment variable writes).
  - Extend `resolve_calibration()` in [nau7802_calibration.py](../../src/helpers/nau7802_calibration.py) with an optional bounded (`5 s`, `verify=True`) OpenBalena tag-read fallback (`NAU7802_CAL_BACKUP` via `BALENA_API_URL`, `BALENA_API_KEY`, `BALENA_DEVICE_UUID`) between Priority 2 (OpenBalena env vars) and Priority 3 ([CalibrationDetails.json](../../src/CalibrationDetails.json)), persisting recovered values to `nau7802.json`.

---

## 4. `CompostBinServer` Changes (FastAPI, MongoDB & Streamlit)

### 4.1 MongoDB Persistence in `MongoDriver`
`CompostBinServer` persists application state in MongoDB (`compost_bin_dev` database via PyMongo `4.6.3`), not SQL tables. All database access belongs in `MongoDriver` (`CompostBinServer/src/core/database/db_driver.py`), with Pydantic v2 models in `CompostBinServer/src/models/calibration.py` (Python 3.10 typing compatible) and startup index creation in `CompostBinServer/src/core/event_handlers.py` (`ensure_calibration_indexes()`):

1. **Collection `compost_bin_dev.device_calibration_sessions`:**
   - Fields: `session_id` (UUID4 string), `device_id` (Pi CPU serial), `balena_uuid` (`Optional[str]`), `action` (`"calibrate_two_point"` | `"tare_only"`), `mass_g` (`float`, default `2000.0`), `gain` (`int`, default `64`), `state` (`"PENDING"` | `"DISPATCHED"` | `"WAIT_EMPTY_CONFIRM"` | `"MEASURING_ZERO"` | `"WAIT_WEIGHT"` | `"MEASURING_SPAN"` | `"WAIT_REMOVE_WEIGHT"` | `"VERIFYING_ZERO"` | `"COMPLETED"` | `"FAILED"` | `"CANCELLED"` | `"EXPIRED"`), `is_active` (`bool`), `step` (`int`), `total_steps` (`int`), `message` (`Optional[str]`), `triggered_by` (`Optional[str]`, operator OIDC email), `zero_offset` (`Optional[float]`), `calibration_factor` (`Optional[float]`), `zero_noise_g` (`Optional[float]`), `loaded_noise_g` (`Optional[float]`), `return_to_zero_error_g` (`Optional[float]`), `error_code` (`Optional[str]`), `cancel_requested` (`bool`), `created_at_utc`, `expires_at_utc`, `updated_at_utc` (all timezone-aware `datetime.now(timezone.utc)`).
   - **Indexes:**
     - Unique index on `[("session_id", ASCENDING)]`.
     - Partial unique index on `[("device_id", ASCENDING)]` with `partialFilterExpression={"is_active": True}` — atomically prevents concurrent active sessions for the same bin (`DuplicateKeyError` -> HTTP `409 Conflict`).
     - Compound index on `[("device_id", ASCENDING), ("created_at_utc", DESCENDING)]` and `[("created_at_utc", DESCENDING)]` for `/latest` and `/history` queries.
   - **Lazy expiry & matched-count checks:** Before creating or polling sessions, transition any `is_active: True` document with `expires_at_utc <= now_utc` to `state="EXPIRED"`, `is_active=False` so a powered-off bin never leaves a permanently wedged `409` lock. Check `matched_count` on every `update_one` call rather than relying on `acknowledged`.

2. **Collection `compost_bin_dev.device_command_polls`:**
   - Upserted on each `GET /api/device/commands/pending` call with `{device_id, balena_uuid, last_polled_at_utc}` (unique index on `device_id`). Provides an exact `< 30 s` poller-online indicator for Streamlit across both MongoDB-enrolled and legacy static-key bins.

### 4.2 FastAPI Security, Routes & `BalenaFleetDirectory` Enrichment
1. **Security (`CompostBinServer/src/core/config.py` & `CompostBinServer/src/core/security.py`):**
   - Cache `AuthPrincipal(source, device_id, balena_uuid, scope)` inside `_VerifiedKeyCache` and expose `validate_device_request` while keeping `validate_request() -> bool` intact for existing routes.
   - Add `validate_admin_request`, verifying `token` in constant time against `/run/secrets/streamlitAPIKey` (`API_KEY` loaded via `dotenv_values` / env) and `config.ADMIN_API_KEYS` (`400` when missing, `401` when unknown, `403` when a valid device key attempts admin access).
2. **Device Routes (`CompostBinServer/src/api/routes/device_calibration.py`):**
   - `GET /api/device/commands/pending?deviceID=<id>`: Validates `deviceID` against `_DEVICE_ID_RE`, verifies `principal.device_id == deviceID` when enrolled, touches `device_command_polls`, atomically transitions an active non-expired `PENDING` session to `DISPATCHED` (or re-returns an unacknowledged `DISPATCHED` session within expiry for Wi-Fi drop resilience), or returns `{"calibration_command": null}`.
   - `POST /api/device/calibration/{session_id}/status`: Verifies `deviceID` matches both the caller principal and `session.device_id`, updates live step/QC metrics (refreshing `expires_at_utc` by 5 minutes while non-terminal, or setting `is_active = False` on `COMPLETED` / `FAILED` / `CANCELLED`), and returns `{"status": true, "cancel_requested": bool}`.
3. **Admin Routes (`CompostBinServer/src/api/routes/admin_calibration.py`):**
   - `POST /api/admin/devices/{device_id}/calibration`: Creates a `PENDING` session (`201`, default 5-minute pickup TTL; `409` if an active session exists), resolving `balena_uuid` via `BalenaFleetDirectory` / `api_keys` and recording `triggered_by`.
   - `POST /api/admin/calibration/{session_id}/cancel`: Immediately transitions `PENDING` / `DISPATCHED` sessions to `CANCELLED` (`is_active = False`), or sets `cancel_requested = True` on in-progress sessions (`404` if `session_id` does not exist).
   - `GET /api/admin/devices/{device_id}/calibration/latest` and `GET /api/admin/calibration/history?deviceID=...&limit=200`.
4. **Fleet Summary Enrichment (`CompostBinServer/src/services/balena_fleet.py`, `src/models/fleet.py`, `src/api/routes/fleet_summary.py`):**
   - Parse `_NAU7802_STATE_TAG = "NAU7802_CALIBRATED_STATE"` alongside `RPI_SERIAL` and `BME688_CALIBRATED_STATE` in `BalenaFleetDirectory._parse_fleet_payload()` (zero extra OpenBalena HTTP calls; `device_tag` is already `$expand`ed).
   - Add optional additive fields `nau7802_state: Optional[str] = None`, `last_calibrated_at: Optional[datetime] = None`, and `last_command_poll_at: Optional[datetime] = None` to `FleetDeviceSummary`. Freshly assembled bins on the bench with **0 uploaded scans** already appear in `GET /api/fleet_summary` as soon as they publish `RPI_SERIAL` or enroll via `/api/auth/enroll` (and now also via `device_command_polls`).

### 4.3 Streamlit "Scale Calibration" View (`CompostBinServer/streamlit/`)
Integrate directly into the refactored Streamlit 1.52 single-page console:
1. **Top-level view & models:**
   - Append `"Scale Calibration"` to `VIEW_OPTIONS` in `CompostBinServer/streamlit/streamlit.py` (`st.segmented_control`), passing the active `sidebar_state.selected_bin`, `sidebar_state.tz_name`, and `user["email"]` from `require_authenticated_user()`.
   - Extend `BinSummary` (`CompostBinServer/streamlit/models.py`), `CompostBinServer/streamlit/views/sidebar.py`, and `CompostBinServer/streamlit/views/fleet_overview.py` to display `NAU7802` calibration state and poller readiness alongside `Online` and `BME688`.
   - Add `start_calibration()`, `cancel_calibration()`, `get_latest_calibration()`, and `get_calibration_history()` to `APIDriver` (`CompostBinServer/streamlit/api_driver.py`).
2. **Wizard UI (`CompostBinServer/streamlit/views/scale_calibration.py`):**
   - **Bin readiness header:** Shows OpenBalena display name, Pi serial, command-poller live indicator (`last_command_poll_at < 30 s`), current `NAU7802_CALIBRATED_STATE`, and last calibrated timestamp. Works identically for 0-scan freshly assembled bins and deployed bins.
   - **One-click controls:** Action radio (**Full 2-Point Calibration** vs. **Empty-Bin Tare Only**), reference mass selector (`2000 g` default, `5000 g` option), PGA gain (`64` default, `128` option), and **Start Calibration** / **Cancel** buttons.
   - **Live visual stepper (`@st.fragment(run_every="1.5s")`):** Calls `api.get_latest_calibration(device_id)` **uncached** (bypassing `@st.cache_data(ttl=30)`) while a session is active, rendering native Streamlit status banners matching the bin's active LED color and voice prompt (e.g., *"Cyan LED — Open lid, verify bin is empty, and close lid"*, *"Purple LED — Open lid, place 2,000 g weight in center, and close lid"*). Calls `st.cache_data.clear()` when a session reaches a terminal state so sidebar/fleet badges update immediately.
   - **Pass / Fail QC Card & Audit Export:** Displays `zero_offset`, `calibration_factor`, `zero_noise_g`, `loaded_noise_g`, `return_to_zero_error_g`, and `triggered_by`, plus a `st.download_button` exporting `GET /api/admin/calibration/history` as a Fleet QC CSV.
   - **CI Security Invariant Compliance:** `CompostBinServer/streamlit/tests/test_app_views.py` (`test_security_invariants_no_unsafe_html_and_no_audio_player`) enforces that **no file in `streamlit/` or `streamlit/views/` contains `unsafe_allow_html` or `st.audio`**. Build all cards using native Streamlit 1.52 primitives (`st.container(border=True)`, `st.status`, `st.info`/`st.warning`/`st.success`/`st.error`, `st.metric`).

---

## 5. Infrastructure & GitOps Changes (`infrastructure/`)

1. **Mount `streamlitAPIKey` into `fastapi` (`infrastructure/truenas-lxc/stacks/compost-bin-server/compose.yaml` & `CompostBinServer/compose.yaml`):**
   - `streamlitAPIKey` (`/mnt/holocron/compostsense/secrets/streamlit/.env` on `lxc-compost`, `./streamlit/.env` in dev) is already declared in `secrets:` and verified by `make -C infrastructure verify-secrets` (`root`-readable in `fastapi`, `UID 2147001001` ACL-readable in `streamlit`).
   - Add `- streamlitAPIKey` under `services.fastapi.secrets` so `validate_admin_request` shares Streamlit's exact secret with zero new host secret files.
2. **Harden Public API Ingress (`infrastructure/hetzner/nginx.conf`):**
   - Inside `server { server_name binapi.aidanbeery.com; ... }`, add `location ^~ /api/admin/ { return 403; }` before `location /` so `/api/admin/*` cannot be invoked from the public internet.
   - Preserve all three Hetzner ingress invariants: (1) `default openbalena_backend;` in `stream` `$ssl_preread_server_name`, (2) zero `PREROUTING` DNAT rules in `/etc/wireguard/wg0.conf`, and (3) `client_max_body_size 100M;` on `binapi.aidanbeery.com`.
   - No changes are needed on the `bins.compostsense.com` vhost; `/_stcore/stream` already configures `Upgrade`/`Connection`, `proxy_buffering off;`, and `86400s` timeouts for `@st.fragment(run_every="1.5s")`.
3. **Verify `fastapi` -> `api.compostsense.com` Routing on `lxc-compost`:**
   - Because `infrastructure/truenas-lxc/stacks/open-balena/local-overrides.patch` binds `open-balena-haproxy` `:443` only to `10.8.0.2`, `192.168.1.127`, and `127.0.0.1` (keeping `100.69.159.10:443` free for Tailscale Nginx), verify during preflight that `fastapi`'s `extra_hosts` (`api.compostsense.com:host-gateway` vs. `api.compostsense.com:10.8.0.2`) reaches `open-balena-haproxy:443` from `mongoNetwork` and that `BALENA_READ_API_KEY` is populated in `/mnt/holocron/compostsense/secrets/.env` so `BalenaFleetDirectory` reads live `NAU7802_CALIBRATED_STATE` tags.
4. **Deployment & Rollback Runbook (Requires Explicit User Authorization):**
   - Read-only preflight: `make -C infrastructure status`, `make -C infrastructure diff`, `make -C infrastructure verify-secrets`.
   - Apply: `make -C infrastructure deploy-hetzner`, `make -C infrastructure deploy-lxc`, and `make -C infrastructure update-lxc` (records `images.prev`, pulls GHCR `:latest`, and verifies `/api/health/heartbeat` + `/_stcore/health`).
   - Instant rollback: `make -C infrastructure rollback-lxc` and `make -C infrastructure rollback-hetzner`.

---

## 6. Verification & Phased Rollout

1. **Phase 1 — `CompostBinServer` & `infrastructure/` Implementation (Additive Backend + UI):**
   - Implement `src/models/calibration.py`, `MongoDriver` calibration/poll methods, `validate_device_request` + `validate_admin_request`, device/admin calibration routes, `BalenaFleetDirectory` `NAU7802_CALIBRATED_STATE` parsing, and Streamlit's `"Scale Calibration"` view.
   - Run FastAPI unit tests (`PYTHONPATH=. pytest -v tests/` in `CompostBinServer`, Python 3.10 compatible) using `FakeMongoClient` covering: device-token rejection (`403`) on `/api/admin/*`, admin-token acceptance, enrolled `deviceID` mismatch rejection (`403`), legacy static-key `deviceID` fallback, `409` active-session conflict, lazy expiry unlock, idempotent `PENDING -> DISPATCHED` polling, cancellation transitions, and `fleet_summary` `nau7802_state` enrichment.
   - Run Streamlit tests (`pytest -v streamlit/tests/` in `CompostBinServer`, Python 3.12) extending `FakeAPIDriver`, `test_api_driver_v2.py`, and `AppTest` coverage in `test_app_views.py` (including `test_security_invariants_no_unsafe_html_and_no_audio_player`).
   - Update `infrastructure/` manifests; once GHCR CI (`CompostBinServer/.github/workflows/docker-images.yml`) publishes `compostsense_api:latest` and `compostsense_web:latest` and the user authorizes deployment, run preflight checks and `deploy-hetzner` / `deploy-lxc` / `update-lxc`.
2. **Phase 2 — TTS Prompt Generation & Sanitized Contract Fixtures (`CompostBinFirmware`):**
   - Implement `tools/generate_calibration_prompts.py`, generate `media/cal_*.wav`, and add a unit test verifying every clip is `RIFF` WAV, `1 ch`, `16-bit PCM`, `44,100 Hz`.
   - Add synthetic JSON contract fixtures (`deviceID` prefixed with `fixture-`, domains using `example.invalid`) under `src/tests/fixtures/contracts/` for `calibration_command.json` and `calibration_status.json` matching `CompostBinServer/src/models/calibration.py`, and validate them in [validate_repository.py](../../tools/validate_repository.py).
3. **Phase 3 — Firmware Coordinator, Poller, LED/Audio Cues & Unit Tests (`CompostBinFirmware`):**
   - Implement `CalibrationCoordinator`, `CommandPoller`, `NAU7802` `raw_stddev` / `APPLY_GAIN` / `RELOAD_CALIBRATION`, `LEDDriver` cyan/purple modes, `SoundController` mute-independent calibration prompts, `MainController` stale-`LidSwitch` clearing + scan suppression + post-calibration `startingWeight` re-seed, and `BalenaTagReporter` / [nau7802_calibration.py](../../src/helpers/nau7802_calibration.py) backup tags.
   - Add deterministic workstation unit tests simulating full lid-open/close sequences, already-open-lid startup, missing-weight retry, mid-sample lid open, return-to-zero failure, mute preservation, `startingWeight` re-seed, scan suppression, timeout, and remote cancel. Verify with `make -C CompostBinFirmware check && make -C CompostBinFirmware test`.
4. **Phase 4 — Bench HIL Validation on One Authorized Pi 5:**
   - With explicit user approval on one test Pi 5, trigger calibration from `bins.compostsense.com`, verify Google OIDC `triggered_by` attribution, Cyan/Yellow/Purple/Green LED cues, voice prompt clarity while the bin is muted, `LidSwitch` transitions, accurate `weight_delta` on the first post-calibration deposit, OpenBalena `NAU7802_CALIBRATED_STATE` / `NAU7802_CAL_BACKUP` tags, and reboot retention before rolling out to manufacturing.
