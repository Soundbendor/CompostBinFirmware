# OpenBalena-Triggered & Voice-Guided Load Cell Calibration Plan

This plan defines a zero-CLI, hands-only load cell calibration workflow for manufacturing and field maintenance. Calibration is triggered directly through openBalena environment variables (or automatic boot-time arming for uncalibrated bench bins), while the bin guides physical weight placement using offline voice prompts, RGBW LED cues, and [LidSwitch.py](../../src/drivers/sensors/LidSwitch.py) open/close transitions—requiring no SSH, keyboard, or `stdout` log access.

It builds directly on the first-party `smbus2` chip driver (`src/drivers/sensors/nau7802_chip.py`), cross-process `/tmp/i2c1.lock` bus lock, trimmed-mean filter ([NAU7802.py](../../src/drivers/sensors/NAU7802.py)), and persistent `/firmware/data/calibration/nau7802.json` store (`src/helpers/nau7802_calibration.py`) introduced in [load_cell_migration.md](load_cell_migration.md).

> [!NOTE]
> **Architecture Decision — Why OpenBalena Env Vars Replaced Streamlit/FastAPI Command Polling**
> An earlier draft proposed a Streamlit calibration wizard backed by FastAPI session endpoints, two new MongoDB collections, dedicated admin auth, and continuous 10-second device polling (~432,000 requests/day across 50 bins for a command triggered once per bin lifecycle). Triggering calibration via openBalena environment variables and reporting QC results via openBalena device tags cuts ~75–80% of the code, produces **zero steady-state HTTP/DB traffic**, keeps FastAPI's OpenBalena credential read-only (`BALENA_READ_API_KEY`), requires **zero `infrastructure/` changes**, and gates field recalibration behind Tailscale-only `admin.compostsense.com`.

> [!IMPORTANT]
> **Cross-Repository & Fleet Deployment Scope**
> - **`CompostBinFirmware` (`ghcr.io/soundbendor/compostsense_firmware:latest`):** `NAU7802` child-process IPC (`raw_stddev`, `APPLY_GAIN`, `RELOAD_CALIBRATION`), `LEDDriver` cyan/purple modes, `SoundController` mute-independent calibration prompts, non-blocking `CalibrationCoordinator` + `MainController.startingWeight` re-seed, `NAU7802_CALIBRATE` / `NAU7802_AUTO_CALIBRATE` startup trigger handling, `recalibrate_token` persistence in `nau7802.json`, `BalenaTagReporter` (`NAU7802_CALIBRATED_STATE`, `NAU7802_CAL_BACKUP`, `NAU7802_CAL_QC`), and `media/cal_*.wav` assets.
> - **`CompostBinServer` *(optional, read-only ~30 LOC)* (`ghcr.io/soundbendor/compostsense_api:latest` & `ghcr.io/soundbendor/compostsense_web:latest`):** Parse `NAU7802_CALIBRATED_STATE` and `NAU7802_CAL_QC` from the existing OpenBalena `device_tag` query in `CompostBinServer/src/services/balena_fleet.py`, expose them as additive optional fields on `GET /api/fleet_summary`, and display them (with a Fleet QC CSV download button) on `bins.compostsense.com`'s existing **Fleet Overview** and sidebar.
> - **`infrastructure/`:** **No changes required** to `infrastructure/hetzner/nginx.conf`, `infrastructure/truenas-lxc/stacks/compost-bin-server/compose.yaml`, or host secrets.
> - **Unchanged contracts:** `POST /api/scan` multipart schema ([scan-upload.md](../protocols/scan-upload.md)), `GET /api/get_image_info` legacy fields consumed by `smart-bin-app`, BLE GATT UUIDs ([bluetooth.md](../protocols/bluetooth.md)), and all FastAPI authentication paths.
> - **Independent rollout:** `CompostBinFirmware` works standalone immediately via `admin.compostsense.com` device tags; the read-only `CompostBinServer` Fleet Overview columns can deploy before or after the firmware release.

---

## 1. End-to-End Architecture & Trigger Lifecycle

```mermaid
sequenceDiagram
    participant Eng as Engineer (Tailscale)
    participant OB as openBalena (admin.compostsense.com)
    participant Bin as Pi 5 Firmware (MainController + NAU7802)
    participant ST as Streamlit Fleet Overview (Read-Only)

    alt Fresh uncalibrated bench bin (NAU7802_AUTO_CALIBRATE=1)
        Note over Bin: Boots with source="fallback" -> arms two_point (2000g, gain=64)
    else Deployed calibrated bin (field recalibration / tare)
        Eng->>OB: Set/bump Device Env Var NAU7802_CALIBRATE=two_point:2000:1 (or tare:1)
        OB->>Bin: balenaSupervisor restarts balena-deploy (~15-20s)
        Note over Bin: env token != nau7802.json["recalibrate_token"] -> arms coordinator
    end

    Note over Bin: Clear stale LidSwitch events, lock /tmp/balena/updates.lock, suspend collectData()
    Bin->>OB: Set tag NAU7802_CALIBRATED_STATE=CALIBRATING
    Bin->>Eng: Cyan LED + Voice: "Scale calibration started. Please open the lid..."
    Eng->>Bin: Opens lid -> verifies empty liner -> closes lid (LidSwitch)

    Bin->>Eng: Spinning Yellow LED + Voice: "Measuring. Please do not touch the bin."
    Bin->>Eng: Purple LED + Voice: "Zero complete. Please open the lid, place the calibration weight..."
    Eng->>Bin: Opens lid -> places 2000g weight -> closes lid

    Bin->>Eng: Spinning Yellow LED + Voice: "Measuring. Please do not touch the bin."
    Bin->>Eng: Cyan LED + Voice: "Measurement complete. Please open the lid, remove..."
    Eng->>Bin: Opens lid -> removes weight -> closes lid

    Bin->>Eng: Spinning Yellow LED (verifying return-to-zero <= 3.0g)
    Note over Bin: Atomic write nau7802.json (incl. recalibrate_token) -> NAU7802.RELOAD_CALIBRATION -> Re-seed startingWeight
    Bin->>OB: Set tags NAU7802_CALIBRATED_STATE=CALIBRATED, NAU7802_CAL_BACKUP={...}, NAU7802_CAL_QC={...}
    Bin->>Eng: Solid Green LED (5s) + Voice: "Calibration complete. The bin is ready."
    Note over Bin: Resumes normal weighing (0 background polling)
    OB-->>ST: Existing BalenaFleetDirectory reads tags -> Fleet Overview shows Pass + QC CSV
```

### 1.1 Environment Variable Contract (`NAU7802_CALIBRATE` & `NAU7802_AUTO_CALIBRATE`)

In openBalena, [docker-compose.yml](../../deploy/docker-compose.yml) defines a single service (`balena-deploy`), so a **Device Environment Variable** is injected into `os.environ` and triggers a `balenaSupervisor` container restart whenever its value changes:

1. **`NAU7802_CALIBRATE` (Per-Device Env Var — Explicit Trigger & Field Re-Arm):**
   - Syntax (case-insensitive, trimmed):
     - `two_point:<mass_g>:<token>` (e.g., `two_point:2000:1`, `two_point:5000:2026-12-20`) — full 2-point empty + span calibration.
     - `two_point:<token>` — shorthand using default `2000 g`.
     - `tare:<token>` (e.g., `tare:1`) — empty-bin zero-offset re-tare only, preserving `calibration_factor` and `gain`.
   - Optional `NAU7802_CAL_GAIN` (integer `64` or `128`, default `64`) selects the target PGA gain for `two_point` calibration.
   - **Idempotent token guard (`recalibrate_token`):** On startup, firmware compares `<token>` against `"recalibrate_token"` stored inside `/firmware/data/calibration/nau7802.json`.
     - If `<token>` differs, firmware **keeps the existing calibration intact** for weighing and arms `CalibrationCoordinator`.
     - When calibration reaches `COMPLETED`, firmware persists `"recalibrate_token": "<token>"` atomically into `nau7802.json`. Even if the operator never deletes `NAU7802_CALIBRATE` in `admin.compostsense.com`, future reboots see `env_token == saved_token` and skip calibration cleanly.
     - To recalibrate the bin months later, bump `<token>` (e.g., `1` → `2` or a new date).
     - Invalid values log one clear warning and are ignored without crashing startup.

2. **`NAU7802_AUTO_CALIBRATE` (Optional Fleet/Device Env Var — Zero-Click Bench Batching):**
   - Defaults to `0` (disabled) so uncalibrated dev units on a desk do not enter calibration mode unexpectedly.
   - When set to `1` (e.g., as a fleet variable during a 50-bin manufacturing run), any bin booting with `calibration.source == "fallback"` (no `nau7802.json` and no env/tag backup) automatically arms `two_point` (`2000 g`, `gain = NAU7802_CAL_GAIN` or `64`).
   - Once completed, `nau7802.json` is written (`source = "guided_two_point"`), so all subsequent boots start directly in normal operation with zero per-device env vars required.

3. **Steady-State Cost & Safety:**
   - Calibrated field bins perform **zero** background HTTP polls, **zero** extra MongoDB reads/writes, and hold **zero** idle sockets.
   - Because `admin.compostsense.com` is Tailscale-only (`100.69.159.10`), an already-calibrated household bin cannot be remotely put into calibration mode from the public internet or via a leaked `FASTAPI_KEY`.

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

*(Clip `3` uses mass-agnostic wording so 2 kg and 5 kg test weights share one committed prompt set.)*

---

## 3. Firmware Changes (`CompostBinFirmware`)

### 3.1 Single-Owner Child-Process IPC in `NAU7802`
[NAU7802.py](../../src/drivers/sensors/NAU7802.py) already owns `NAU7802Chip` inside its child `DriverManager` process under `I2CBusLock("/tmp/i2c1.lock")`. Keep all `/dev/i2c-1` register traffic inside `NAU7802`:
- **Extend `NAU7802.createDataDict()`:**
  - `raw_stddev`: `Value("d", 0.0)` — population standard deviation of `ScaleFilter` in raw ADC counts. On an uncalibrated bin booting with [CalibrationDetails.json](../../src/CalibrationDetails.json) (`LEGACY_FALLBACK_GAIN = 16`), evaluating settling in raw counts against theoretical counts-per-gram prevents a placeholder factor from distorting Step 1 settling.
  - `active_gain`: `Value("i", 0)` — current PGA gain configured on the chip.
  - `requested_gain`: `Value("i", 64)` — target PGA gain requested by `CalibrationCoordinator`.
  - `cal_cmd_ack` / `cal_cmd_error`: `Value("i", 0)` — completion and fault flags for gain/reload operations.
- **Add `APPLY_GAIN` and `RELOAD_CALIBRATION` events to `NAU7802`:**
  - `APPLY_GAIN`: Re-initializes the chip at `requested_gain` (`LDO = 3.0 V`, `SPS = 10`, `CALMOD_INTERNAL`, 5-sample flush) and clears `ScaleFilter` in memory without modifying `nau7802.json`. Used at calibration start and to restore prior gain on timeout/failure.
  - `RELOAD_CALIBRATION`: Calls `resolve_calibration()` after `CalibrationCoordinator` atomically writes `/firmware/data/calibration/nau7802.json`, reconfigures chip gain if needed, clears `ScaleFilter`, and seeds the new window without restarting the container.

### 3.2 Visual & Audio Cues (`LEDDriver` & `SoundController`)
- **[LEDDriver.py](../../src/drivers/sensors/LEDDriver.py):** Strip order is `neopixel.GRBW`, accepting `(R, G, B, W)` tuples. Add two modes and matching events alongside `PROCESSING` (spinning amber), `DONE` (solid green), and `ERROR` (solid red):
  - `CAL_WAIT_EMPTY` — breathing/pulsing **Cyan** `(0, 180, 255, 0)` (identify bin / confirm empty / remove weight).
  - `CAL_WAIT_WEIGHT` — breathing/pulsing **Purple** `(180, 0, 255, 0)` (place reference weight).
- **[SoundController.py](../../src/drivers/sensors/SoundController.py):** `SoundController.playClip()` already wraps every playback in ALSA `unmuteSpeaker()` and `muteSpeaker()`; `self.isMuted` only gates normal operational branches in `measure()`. Add `cal_prompt_id = Value("i", 0)` in `createDataDict()` plus event `PLAY_CAL_PROMPT` so calibration prompts call `self.playClip()` unconditionally without mutating `self.isMuted` or `../data/config.json`.

### 3.3 Non-Blocking `CalibrationCoordinator` (`src/drivers/CalibrationCoordinator.py`)
Driven on every [MainController.py](../../src/drivers/MainController.py) loop tick (~50 ms) using [LidSwitch.py](../../src/drivers/sensors/LidSwitch.py):
- **Startup evaluation:** After `MainController.__init__()` initializes drivers and resolves current calibration, parse `NAU7802_CALIBRATE` / `NAU7802_AUTO_CALIBRATE` / `NAU7802_CAL_GAIN` (via a pure helper in `src/helpers/nau7802_calibration.py`). If armed, call `calibration_coordinator.start(...)` before entering the main loop.
- **Stale `LidSwitch` event hygiene & physical confirmation gate:**
  - `MainController.handleCallbacks()` currently consumes `LidSwitch.LID_CLOSED` without clearing `LidSwitch.LID_OPENED`. `CalibrationCoordinator.start()` explicitly clears both `LidSwitch.LID_OPENED` and `LidSwitch.LID_CLOSED` and snapshots `LidSwitch.data["Lid_State"]`.
  - Requires a fresh physical `OPEN -> CLOSED` transition before zeroing—preventing an unattended container restart from overwriting calibration while compost or debris sits inside.
- **Scan suppression:** While `calibration_coordinator.is_active` is `True`, `MainController.handleCallbacks()` routes lid events exclusively to `CalibrationCoordinator` and skips `collectData()`, so calibration lid closures never capture cameras, run ASR, or enqueue `/api/scan` uploads.
- **Post-calibration `startingWeight` re-seed:** When a session completes (`two_point` or `tare`) and `NAU7802.RELOAD_CALIBRATION` settles, `MainController` updates `self.startingWeight` and `self._lastCapturedWeight` to the new settled reading (`~0.0 g`). Without this re-seed, a bin booting with an uncalibrated dead-load offset would report a large negative `weight_delta` on its first real compost deposit.
- **Forgiving error recovery & cancellation:**
  - Opening the lid mid-measurement (`MEASURING_ZERO`, `MEASURING_SPAN`, `VERIFYING_ZERO`) discards partial samples and waits cleanly for the next `LID_CLOSED`.
  - Closing the lid in `WAIT_WEIGHT` without placing the weight (raw count delta `< 200 g` equivalent) plays `calWeightMissing.wav` and re-arms `WAIT_WEIGHT` instead of aborting.
  - Sanity checks fail fast (`calFailSensor.wav`) on `healthy == 0`, rail saturation, non-positive `calibration_factor` (reversed load-cell leads), or factor outside `±25%` of expected cell/gain sensitivity, and fail (`calFailZeroReturn.wav`) if `|return_to_zero_error_g| > 3.0 g`.
  - A **5-minute inactivity timeout** plays `calCancelled.wav`, restores the prior gain/calibration via `NAU7802.APPLY_GAIN` / `RELOAD_CALIBRATION`, and resumes normal bin operation cleanly (without persisting `recalibrate_token` so a retry on the next restart still works). Removing `NAU7802_CALIBRATE` in `admin.compostsense.com` also exits immediately on container restart.
- **balenaOS update lock:** Best-effort exclusive `fcntl.flock` on `/tmp/balena/updates.lock` (when `/tmp/balena` is present, without requiring `io.balena.features.supervisor-api` changes in [docker-compose.yml](../../deploy/docker-compose.yml)) so an OTA release cannot terminate the container mid-calibration.

### 3.4 OpenBalena Device Tags & SD-Card Recovery
Reuse [BalenaTagReporter.py](../../src/drivers/BalenaTagReporter.py) (which already runs non-blocking retries with exponential backoff and TLS verification):
- **Three device tags published by firmware** (device tags never trigger `balenaSupervisor` container restarts):
  1. `NAU7802_CALIBRATED_STATE`: `UNCALIBRATED` | `CALIBRATING` | `CALIBRATED` | `TARE_ONLY` | `FAILED` | `UNHEALTHY` (published on boot from resolved calibration state, updated to `CALIBRATING` on start, and updated to `CALIBRATED` / `TARE_ONLY` / `FAILED` on finish).
  2. `NAU7802_CAL_BACKUP`: compact JSON `{"f":...,"z":...,"g":64,"ldo":3.0,"sps":10,"ts":"..."}` (`< 120` chars).
  3. `NAU7802_CAL_QC`: compact JSON `{"mode":"two_point","mass_g":2000,"rtz_g":0.4,"z_std_g":0.12,"l_std_g":0.18,"ok":true,"ts":"..."}` (`< 140` chars; gives manufacturing engineers pass/fail QC numbers in both `admin.compostsense.com` and `bins.compostsense.com` without SSH).
- **Schema update & SD-card recovery in `src/helpers/nau7802_calibration.py`:**
  - Add optional `recalibrate_token: str | None = None` to `NAU7802Calibration` (`to_dict` / `from_dict`, fully backward-compatible with existing `nau7802.json` files).
  - Add optional bounded (`5 s`, `verify=True`) OpenBalena tag-read recovery (`NAU7802_CAL_BACKUP` via `BALENA_API_URL`, `BALENA_API_KEY`, `BALENA_DEVICE_UUID`) between Priority 2 (OpenBalena env vars) and Priority 3 ([CalibrationDetails.json](../../src/CalibrationDetails.json)), persisting recovered values to `nau7802.json`.

---

## 4. Optional Read-Only Visibility in `CompostBinServer` (~30 LOC)

Because `CompostBinServer/src/services/balena_fleet.py` already queries `GET /v6/device?$expand=device_tag($select=tag_key,value)` using its existing read-only `BALENA_READ_API_KEY`, surfacing scale calibration status and manufacturing QC metrics in Streamlit takes zero new endpoints, zero MongoDB changes, and zero extra OpenBalena API calls:

1. **`CompostBinServer/src/services/balena_fleet.py`:** Parse `_NAU7802_STATE_TAG = "NAU7802_CALIBRATED_STATE"` and `_NAU7802_QC_TAG = "NAU7802_CAL_QC"` (strict `json.loads` with fail-open `None` on malformed JSON) into `BalenaDeviceRecord`.
2. **`CompostBinServer/src/models/fleet.py` & `src/api/routes/fleet_summary.py`:** Add optional additive fields `nau7802_state: Optional[str] = None` and `nau7802_qc: Optional[dict[str, Any]] = None` to `FleetDeviceSummary`. Freshly assembled 0-scan bench bins already appear in `GET /api/fleet_summary` once they publish `RPI_SERIAL` or enroll via `/api/auth/enroll`.
3. **`CompostBinServer/streamlit/` (`models.py`, `views/sidebar.py`, `views/fleet_overview.py`):**
   - Display `NAU7802` state alongside `Online` and `BME688` in the sidebar and **Fleet Overview** table, plus a native `st.download_button` exporting **Fleet Calibration QC CSV** from the already-loaded `bins` list.
   - Honor `CompostBinServer/streamlit/tests/test_app_views.py` (`test_security_invariants_no_unsafe_html_and_no_audio_player`): zero `unsafe_allow_html` and zero `st.audio`.
4. **Preflight check on `lxc-compost` (read-only):** Before relying on `bins.compostsense.com` to display live `NAU7802_*` tags, verify `BALENA_READ_API_KEY` is populated in `/mnt/holocron/compostsense/secrets/.env` and that `fastapi` can reach `api.compostsense.com:443` (`open-balena-haproxy` binds `10.8.0.2`, `192.168.1.127`, and `127.0.0.1` per `infrastructure/truenas-lxc/stacks/open-balena/local-overrides.patch`).

---

## 5. Verification & Phased Rollout

1. **Phase 1 — TTS Prompt Generation (`CompostBinFirmware`):**
   - Implement `tools/generate_calibration_prompts.py`, generate `media/cal_*.wav`, and add a unit test verifying every clip is `RIFF` WAV, `1 ch`, `16-bit PCM`, `44,100 Hz`.
2. **Phase 2 — Firmware Trigger Parsing, Coordinator, IPC, LED/Audio Cues & Tags (`CompostBinFirmware`):**
   - Implement `NAU7802_CALIBRATE` / `NAU7802_AUTO_CALIBRATE` parsing and `recalibrate_token` persistence in `src/helpers/nau7802_calibration.py`.
   - Implement `NAU7802` `raw_stddev` / `APPLY_GAIN` / `RELOAD_CALIBRATION`, `LEDDriver` cyan/purple modes, `SoundController` mute-independent calibration clips, `CalibrationCoordinator`, `MainController` stale-`LidSwitch` clearing + scan suppression + post-calibration `startingWeight` re-seed, and `BalenaTagReporter` tags (`NAU7802_CALIBRATED_STATE`, `NAU7802_CAL_BACKUP`, `NAU7802_CAL_QC`).
   - Add deterministic workstation unit tests simulating:
     - `two_point` and `tare` env-var parsing, invalid value handling, and `recalibrate_token` idempotency across reboots,
     - `NAU7802_AUTO_CALIBRATE=1` arming only when `source == "fallback"`,
     - full lid-open/close sequences, already-open-lid startup, stale `LID_OPENED` suppression, missing-weight retry, mid-sample lid open, return-to-zero failure, mute preservation, `startingWeight` re-seed, scan suppression, and 5-minute timeout recovery.
   - Verify with `make -C CompostBinFirmware check && make -C CompostBinFirmware test`.
3. **Phase 3 — Optional Read-Only Fleet Overview Columns (`CompostBinServer`):**
   - Extend `BalenaFleetDirectory`, `FleetDeviceSummary`, `BinSummary`, `sidebar.py`, and `fleet_overview.py`.
   - Extend unit tests in `CompostBinServer/tests/test_fleet_and_parity.py` (`PYTHONPATH=. pytest -v tests/`) and `CompostBinServer/streamlit/tests/test_app_views.py` (`pytest -v streamlit/tests/`).
   - After CI publishes `compostsense_api:latest` and `compostsense_web:latest`, deploy with user authorization via `make -C infrastructure update-lxc` (rollback: `make -C infrastructure rollback-lxc`).
4. **Phase 4 — Bench HIL Validation on One Authorized Pi 5:**
   - With explicit user approval on one test Pi 5:
     - Test bench auto-arm (`NAU7802_AUTO_CALIBRATE=1` with no `nau7802.json`) and verify Cyan/Yellow/Purple/Green LEDs, speaker voice clarity while muted, lid-switch transitions, `startingWeight` delta on the first post-calibration deposit, and `NAU7802_*` tags in `admin.compostsense.com` and `bins.compostsense.com`.
     - Reboot and verify calibrated normal startup without re-arming.
     - Set `NAU7802_CALIBRATE=tare:1` in `admin.compostsense.com`, verify single-restart field re-tare, reboot again without clearing the env var, and verify `recalibrate_token` prevents re-triggering before rolling out to manufacturing.
