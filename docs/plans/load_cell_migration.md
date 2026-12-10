# NAU7802 Load Cell Driver Migration & Fleet Calibration Plan

This document records the audit of Python NAU7802 driver alternatives, the migration plan to replace `pynau7802` with a first-party `smbus2` driver, and the physical device calibration strategy for a 50-bin fleet using OIML C2 load cells. It expands on findings **1.2**, **1.4**, and **1.5** in [firmware_code_review.md](firmware_code_review.md#L62-L95) and is designed to work with both the current `multiprocessing` runtime and the planned [asyncio_migration.md](asyncio_migration.md) architecture.

> [!IMPORTANT]
> **Affected Areas & Contract Boundaries**
> - **Hardware:** Changes NAU7802 register configuration (`LDO = 3.0 V`, PGA gain, `10/20 SPS` mains rejection, `PGA_CAP_EN`, chopper clock disable, and `CALMOD_INTERNAL` AFE calibration).
> - **Persistent Data:** Introduces per-device `/firmware/data/calibration/nau7802.json` (protected from `DebugService._clearCache()`) and removes automatic boot-time taring. Retains [CalibrationDetails.json](../../src/CalibrationDetails.json) strictly as a non-zero fallback.
> - **Server Contract ([scan-upload.md](../protocols/scan-upload.md)):** Unchanged. `total_weight` and `weight_delta` remain numeric values in grams.
> - **Bluetooth Contract ([bluetooth.md](../protocols/bluetooth.md)):** Unchanged in this migration (an authenticated empty-bin re-tare characteristic is noted as a future coordinated enhancement).
> - **Container / Dependencies:** Removes `pynau7802` and `[tool.uv] override-dependencies` from [pyproject.toml](../../pyproject.toml); adds zero new third-party dependencies.
> - **Fleet Deployment:** All 50 bins continue running one identical Docker image. Per-bin calibration lives on `/firmware/data` with optional openBalena per-device environment variable backups (`NAU7802_CALIBRATION_FACTOR`, `NAU7802_ZERO_OFFSET`, `NAU7802_GAIN`).

---

## 1. Why `PyNAU7802` Must Be Replaced

Inspection of the installed `pynau7802==0.2.2` package and [NAU7802.py](../../src/drivers/sensors/NAU7802.py) shows defects in both the upstream library and the firmware wrapper:

### Upstream `pynau7802` Library Defects
1. **Abandoned upstream & stale dependency cap:** Last published May 14, 2023 (`v0.2.2`, 283 lines total), capping `smbus2 (>=0.4.2,<0.5.0)` and Python classifiers at `3.11`. This already forced `[tool.uv] override-dependencies = ["smbus2==0.6.1"]` in [pyproject.toml](../../pyproject.toml#L35-L36).
2. **Import-time `/dev/i2c-1` hardware open & FD leak:** `NAU7802.begin()` defines `wire_port: smbus2.SMBus = smbus2.SMBus(1)` as a default parameter. Python evaluates default arguments at module import time, which opens `/dev/i2c-1` simply by running `import PyNAU7802`—leaking an unclosed file descriptor on Raspberry Pi hardware and crashing workstation tests unless `sys.modules["PyNAU7802"]` is stubbed before import (as in [main_controller_capture_test.py](../../src/tests/unit/drivers/main_controller_capture_test.py#L16)).
3. **Silent I2C error masking & data corruption:**
   - `getRegister()` catches `OSError` and returns `-1`. Because `-1 & (1 << bit)` is always non-zero in two's complement, `getBit()` returns `True` on every failed I2C read—making `available()` report data ready on a dead bus, `powerUp()` skip waiting for `PUR`, and read-modify-write helpers (`setGain`, `setLDO`, `setSampleRate`, `setBit`) write corrupted `0xFF`-masked values back to control registers.
   - `getReading()` returns `False` (integer `0`) on `OSError`, mixing bogus `0` ADC counts into averages.
   - `getAverage()` hardcodes a `1.0 s` timeout regardless of sample count or SPS and silently returns `0` on timeout. `getWeight()` then computes `(0 - zeroOffset) / calFactor`, emitting massive phantom weight spikes whenever `/dev/i2c-1` stalls.

### Firmware Wrapper & Orchestration Defects
- **4.5 V LDO dropout on 3.3 V supply:** [NAU7802.py](../../src/drivers/sensors/NAU7802.py#L62) sets `NAU7802_LDO_4V5`, violating the Nuvoton datasheet requirement `DVDD >= VLDO + 0.3 V` on the Raspberry Pi 3.3 V rail and coupling supply noise directly into bridge excitation.
- **Boot-time tare wipes compost weight:** [MainController.py](../../src/drivers/MainController.py#L183-L185) triggers `NAU7802.TARE` on every boot/restart/OTA update, zeroing out existing compost in the bin.
- **Concurrent weight-read races:** [MainController.py](../../src/drivers/MainController.py#L117-L121), [MainController.py](../../src/drivers/MainController.py#L201-L203), and [MainController.py](../../src/drivers/MainController.py#L340-L345) read `weight` three separate times while `NAU7802` mutates it asynchronously, and `tareScale()` clears `TARE` before updating `data["weight"].value`.
- **Unlocked `/dev/i2c-1` contention:** Continuous 1 ms polling inside `getAverage()` collides with [MLX90640.py](../../src/drivers/sensors/MLX90640.py) and [BME688.py](../../src/drivers/sensors/BME688.py) on `/dev/i2c-1`.
- **Unsafe calibration & unit bugs:** Default `calibration_factor = 0` triggers `ZeroDivisionError`; `calibrate()` uses an undersized 100 g weight with 8 samples and never persists the result; [load_cell_test.py](../../src/load_cell_test.py#L37) prints gram-scaled values labeled as `"kg"`.

---

## 2. Evaluation of Python & Linux NAU7802 Alternatives

| Option | Package / Source | Maintenance | I2C Stack | Error Handling | Verdict for Smart Compost Bin |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **1. First-Party Thin `smbus2` Driver** *(Recommended)* | In-repo module (~130 LOC) using `smbus2==0.6.1` | First-party (`smbus2` active, already locked) | Direct `smbus2` + injectable bus lock (`fcntl.flock` / `threading.Lock`) | Raises typed exceptions on NACK, timeout, `CAL_ERROR`, or rail saturation | **Best fit.** NAU7802 uses only 7 registers; gives full control over cross-process I2C locking, datasheet init, `CALMOD_INTERNAL`, and unit-test fakes with zero extra deps. |
| **2. Adafruit / CedarGrove CircuitPython** *(Vetted Fallback)* | `cedargrove-nau7802` (`adafruit/CircuitPython_NAU7802`) | Active (`v2.1`, Mar 2026) | `adafruit-blinka` + `busdevice` + `register` *(Blinka already in [pyproject.toml](../../pyproject.toml#L8))* | Propagates real `OSError`; returns raw 24-bit counts (`read()`) | **Strong external alternative** if an external register wrapper is preferred. Still requires wrapping calls in our own cross-process lock and compost-bin settling/outlier filter. |
| **3. Official SparkFun Qwiic Python** | `sparkfun-qwiic-nau7802` (`sparkfun/qwiic_nau7802_py`) | Active (Mar 2025) | `sparkfun-qwiic-i2c` (wraps `smbus2`) | **Weak:** retains Arduino `get_average() -> 0` timeout ambiguity | **Not recommended.** Inherits the same `return 0` timeout failure mode as `PyNAU7802` and introduces a redundant 3rd I2C abstraction layer. |
| **4. Linux Kernel IIO Driver** | `drivers/iio/adc/nau7802.c` + custom `.dtbo` overlay | Active (mainline Linux) | Kernel I2C mutex + sysfs (`/sys/bus/iio/...`) | Clean kernel errno + automatic bus serialization | **Not recommended for balenaOS fleet.** Requires verifying `CONFIG_NAU7802` and managing custom `.dtbo` host overlays across 50 devices; limits runtime `CALMOD_INTERNAL` and PGA capacitor tuning. |

### Recommendation
Replace `pynau7802` with a **first-party thin `smbus2` register driver (~130 LOC)** paired with a dedicated **compost-scale signal filter** and **persistent per-device calibration store**.

---

## 3. Target Architecture & Signal Processing

Keep hardware access synchronous inside a small chip module and separate it from process/async orchestration so the exact same module works today under `DriverManager` and after [asyncio_migration.md](asyncio_migration.md):

```mermaid
flowchart LR
    Cal["nau7802_calibration.py\n(/firmware/data/calibration/nau7802.json\n+ Balena env fallback)"] --> Driver["NAU7802 Driver / Service\n(Trimmed-Mean Filter + Settling Gate\n+ Temp-Triggered Internal Cal)"]
    Driver --> Chip["NAU7802Chip (~130 LOC)\n(smbus2 + Injectable I2C Lock)"]
    Chip --> Bus["/dev/i2c-1 @ 0x2A\n(fcntl.flock today / threading.Lock in asyncio)"]
    Driver --> MC["MainController\n(Single Atomic Weight Snapshot per Scan)"]
```

### 3.1 Low-Level Chip Driver (`src/drivers/sensors/nau7802_chip.py`)
- **Dependency injection & mockability:** Accept `bus: SMBusProtocol | None = None`, `bus_factory`, and `lock: ContextManager = nullcontext()`. Never touch `/dev/i2c-1` at import time or inside `__init__()`.
- **Typed exceptions (never silent `0` or `-1`):**
  - `NAU7802Error` (base)
  - `NAU7802IOError` (wraps `OSError` / NACK)
  - `NAU7802TimeoutError` (`PUR`, `CALS`, or `CR` polling exceeded bounded deadline)
  - `NAU7802CalibrationError` (`CAL_ERROR` bit set after AFE calibration)
  - `NAU7802SaturationError` (raw 24-bit signed code hits `±8,388,607` rail, indicating open/shorted bridge wiring or severe overload)
- **Datasheet-complete initialization sequence (Nuvoton NAU7802 §9.1 & §9.14):**
  1. Verify device ACK and `DEVICE_REV (0x1F) & 0x0F == 0x0F`.
  2. Reset registers (`PU_CTRL.RR = 1`, sleep `1 ms`, `PU_CTRL.RR = 0`).
  3. Power up digital & analog (`PUD = 1`, `PUA = 1`) and poll `PUR == 1` (timeout `100 ms`).
  4. Configure **`LDO = 3.0 V`** (`CTRL1.VLDO = 0b101`, `PU_CTRL.AVDDS = 1`) so `DVDD (3.3 V) >= VLDO (3.0 V) + 0.3 V`.
  5. Configure **`Gain`** (default `GAIN_64` or `GAIN_128`, validated on bench hardware against the C2 load cell's `mV/V` rating and empty-bin dead-load headroom; see §3.3).
  6. Configure **`SPS = 10`** (default; configurable to `20` or `40`): at **10 SPS**, the NAU7802's digital FIR filter delivers simultaneous **50 Hz / 60 Hz mains rejection up to -90 dB** at **50 nV RMS noise** and reduces `/dev/i2c-1` polling traffic by **100×** compared to the current 1 ms spin loop.
  7. Write `ADC (0x15) = 0x30` (disable ADC chopper clock per §9.1) and set `PGA_PWR (0x1C)` bit 7 (`PGA_CAP_EN = 1` for the 330 pF decoupling capacitor on Channel 1 per §9.14).
  8. Sleep `50 ms` for LDO and decoupling capacitor stabilization.
  9. Run **`calibrate_internal()` (`CALMOD = 00`)** and wait for `CALS == 0` + `CAL_ERROR == 0` (timeout `1000 ms`).
  10. Flush and discard the first **5** ADC conversions.
- **Safe online thermal drift recalibration (`CALMOD = 00`):**
  - Setting `CTRL2.CALMOD = 00` (**Internal Offset Calibration**) internally disconnects the external `A+`/`A-` pins and calibrates out only the chip's internal PGA offset.
  - Because external bridge inputs are disconnected during `CALMOD = 00`, **any compost currently sitting in the bin is completely ignored**. The driver can safely invoke `calibrate_internal()` on every boot and periodically when [BME688.py](../../src/drivers/sensors/BME688.py) detects a $>3\text{ °C}$ ambient temperature shift—without zeroing out the bin's loaded mass.
- **Deterministic cleanup:** Implement `close()` to power down (`power_down()`, best-effort) and close the owned `SMBus` file descriptor.

### 3.2 Compost-Bin Signal Filter & Settling Gate (`src/drivers/sensors/NAU7802.py`)
- **Paced burst sampling:** Acquire each sample with the I2C lock held *only* for the single `available()` check and 3-byte `ADCO_B2..B0` read (`< 1 ms` lock hold), sleeping `0.05–0.10 s` outside the lock between conversions (matching `10–20 SPS`). This eliminates the 2.5 s `/dev/i2c-1` lock starvation against `MLX90640` and `BME688`.
- **Outlier rejection:** Maintain a rolling window of the last `N = 20` valid raw readings (2.0 s at 10 SPS) and compute a **20% trimmed mean** (dropping the lowest 4 and highest 4 readings) so mechanical lid slams, scrap impacts, or transient vibration spikes do not skew readings.
- **Settling verification after lid closure:** Instead of an unverified `time.sleep(6)` in [MainController.py](../../src/drivers/MainController.py#L339), wait up to a bounded deadline (e.g., `8.0 s`) until the rolling window's standard deviation falls below `SETTLE_STDDEV_G` (e.g., `2.0 g`), logging a warning if the bin is still vibrating at timeout rather than hanging.
- **Single atomic scan snapshot:** In [MainController.py](../../src/drivers/MainController.py), read `current_weight` **once** after settling and compute:
  - `total_weight = current_weight`
  - `weight_delta = current_weight - self.startingWeight`
  - `self.startingWeight = current_weight`
- **Fault health reporting:** Track consecutive I2C/timeout/saturation errors. After `MAX_CONSECUTIVE_ERRORS` (e.g., 5), log an error, mark sensor health degraded (and attempt bounded re-initialization with backoff) instead of overwriting `data["weight"]` with `0`-derived phantom values.

### 3.3 Persistent Calibration Store (`src/helpers/nau7802_calibration.py`)
Store per-device calibration at **`/firmware/data/calibration/nau7802.json`** (written atomically via temp file + `fsync` + `os.replace` + parent directory `fsync`):

```json
{
  "schema_version": 1,
  "unit": "g",
  "calibration_factor": 168.73,
  "zero_offset": 124830.5,
  "gain": 64,
  "ldo_volts": 3.0,
  "sample_rate_sps": 10,
  "calibration_mass_g": 2000.0,
  "calibrated_at_utc": "2026-12-10T20:00:00Z",
  "source": "bench_two_point"
}
```

> [!WARNING]
> **Critical Invariant — `gain` and `calibration_factor` Are Coupled**
> Changing PGA gain (e.g., from `GAIN_16` to `GAIN_64` or `GAIN_128`) multiplies ADC counts per gram by `4×` or `8×`. Always store `gain` alongside `calibration_factor` and `zero_offset`, configure the chip to the stored `gain` (or refuse mismatched factors), and validate `calibration_factor != 0` and finite values on load.

- **Cache-clear protection:** Placing calibration under `/firmware/data/calibration/` naturally avoids `os.path.isfile()` deletion in `DebugService._clearCache()` ([NetworkDriver.py](../../src/drivers/NetworkDriver.py#L365-L378)). Also add `"calibration"` to a `PROTECTED_DATA_DIRS` constant alongside `PROTECTED_DATA_FILES` in [DeviceKeyManager.py](../../src/drivers/DeviceKeyManager.py#L29) so future recursive cache wipes cannot destroy device calibration.
- **No automatic boot tare:** Remove the boot-time `NAU7802.TARE` sequence from [MainController.py](../../src/drivers/MainController.py#L167-L186). On boot, load `zero_offset` and `calibration_factor` from persistent calibration, run `CALMOD_INTERNAL` (which preserves loaded mass), take an initial settled reading, and initialize `self.startingWeight` to that current loaded bin weight so the next deposit reports an accurate `weight_delta`.

---

## 4. Physical Device Calibration Strategy (50-Bin Fleet, OIML C2 Load Cells)

### 4.1 Metrology Reality of OIML C2 Load Cells
In the linear model $\text{Weight (g)} = (\text{ADC}_{\text{raw}} - \text{ZeroOffset}) / \text{CalibrationFactor}$:

1. **`ZeroOffset` (Tare / Intercept) MUST be per-bin.**
   - Load cell factory Zero Balance tolerance ($\pm 1\text{–}2\%$ FS $\approx \pm 100\text{–}400\text{ g}$ on a 10–20 kg cell) plus mechanical dead-load and bolt-preload variance ($\pm 50\text{–}300\text{ g}$) makes a fleet-wide zero offset unusable.
2. **`CalibrationFactor` (Slope / Span) depends on the datasheet's *Rated Output Tolerance*, NOT the C2 class alone.**
   - **OIML R60 Class C2** ($n_{\max} = 2{,}000$ divisions) guarantees that *each individual load cell* has low non-linearity, hysteresis, creep ($\le \sim 0.03\text{–}0.05\%$ FS), and temperature drift ($\le \sim 0.002\%/\text{°C}$) **after span calibration**. It does **not** constrain unit-to-unit `mV/V` sensitivity spread.
   - Because single-point platform cells are typically sold untrimmed, inspect the exact units on the load cell datasheet:
     - **`2.0 ± 0.2 mV/V` (`± 10%`)** or **`2.0 ± 0.1 mV/V` (`± 5%`)**: Sharing one fleet factor introduces up to **$\pm 5\text{–}10\%$** systematic proportional weight error per bin (affecting both `total_weight` and `weight_delta`). **Per-bin span calibration is required** for accurate cross-household data or depth-to-mass modeling.
     - **`± 0.1%` to `± 0.25%`** (i.e., **`± 0.002` to `± 0.005 mV/V`**, explicitly factory output-trimmed): One fleet factor keeps all 50 bins within ~$\pm 1\text{–}2\%$ (limited only by mechanical mounting).
   - **NAU7802 contribution:** Once `LDO` is fixed to `3.0 V` (eliminating 4.5 V dropout), the measurement is ratiometric (`AVDD = VREF`), so chip-to-chip LDO voltage differences cancel out and calibrated NAU7802 gain error is negligible ($\le \pm 0.01\%\text{–}0.2\%$).
   - **Benefit of C2 cells:** High linearity and built-in temperature compensation mean a **simple 2-point linear calibration (0 g + one heavy reference mass)** is completely sufficient—no multi-point curve fitting or per-bin temperature-slope lookup table is needed.

### 4.2 Pre-Rollout Pilot Gate (First 5–10 Assembled Bins)
Before calibrating all 50 bins, run the guided bench calibration script (§4.3) on the first **5–10 assembled bins** using a certified **2 kg or 5 kg** reference mass:
- **Inspect the spread of `calibration_factor` across those bins:**
  - If max deviation from the batch mean is **$\le \pm 1\%$** *and* $\pm 1\text{–}2\%$ accuracy meets study goals, you may optionally use the batch mean as a fleet-wide `calibration_factor` (while still recording per-bin `zero_offset`).
  - If the spread is **$> \pm 1\text{–}2\%$** (expected for untrimmed `± 0.2 mV/V` C2 single-point cells), run the 2-point bench calibration on all 50 bins.
- **Verify PGA gain headroom:** Confirm during the pilot that `(empty_bin_dead_load + max_expected_compost_kg)` stays below **75%** of the NAU7802 differential full-scale range ($\pm 0.5 \cdot V_{\text{REF}} / \text{Gain}$, e.g., $\pm 23.4\text{ mV}$ at `GAIN_64` or $\pm 11.7\text{ mV}$ at `GAIN_128` with `VLDO = 3.0 V`). Pick the highest gain (`64` or `128`) that leaves $\ge 25\%$ overload margin, then freeze that gain across the fleet.
- **Note on individual cell test certificates:** If the C2 load cells ship with individual factory certificates listing exact `mV/V` per serial number, scaling a reference bin's factor by $\text{mV/V}_i / \text{mV/V}_{\text{ref}}$ gets within ~$\pm 1\%$, though placing a physical 2–5 kg weight during the mandatory empty-bin tare step adds only ~30 seconds per bin and calibrates out enclosure mounting tolerances too.

### 4.3 Factory / Bench Calibration SOP (~60–90 Seconds per Bin)
Because every bin already requires a bench check while empty to record its `zero_offset`, piggybacking the known-weight step takes **~45–75 minutes total for a 50-bin fleet**.

**Equipment:** Level bench, fully assembled bin with inner bucket/liner installed, certified **2 kg or 5 kg** Class M1/F2 test weight (never the 100 g weight currently in [NAU7802.py](../../src/drivers/sensors/NAU7802.py#L110)), and an optional **1 kg** check weight.

**Guided CLI Procedure (`src/tools/calibrate_load_cell.py`):**
1. **Warm-up & hardware self-check:** Power the bin for $\ge 5\text{–}10$ minutes so electronics reach steady temperature. Stop the production firmware service (or run before starting it) so no other process holds the scale. The script verifies NAU7802 revision `0x0F`, applies `LDO=3.0 V`, `Gain`, `SPS=10`, runs `CALMOD_INTERNAL`, and discards 5 samples.
2. **Step 1 — Empty-bin zero (`zero_offset`):** Operator ensures the bin is empty (liner in place, lid closed). Script waits for mechanical settling (`stddev` below threshold across 30 samples $\approx 3\text{ s}$) and records `zero_offset`.
3. **Step 2 — Span (`calibration_factor`):** Operator places the certified **2000 g** or **5000 g** mass centered in the bin and closes the lid. Script waits for settling across 30 samples and computes:
   $$\text{calibration\_factor} = \frac{\text{loaded\_counts} - \text{zero\_offset}}{\text{mass\_g}}$$
   - **Sanity guardrails:** Automatically fail if `calibration_factor <= 0` (reversed `E+`/`E-` or `A+`/`A-` load cell leads!), if counts saturate near `±8,388,607`, or if `calibration_factor` falls outside $\pm 25\%$ of the expected theoretical value for the cell's capacity, nominal `mV/V`, and configured `Gain` (catches binding enclosures or wrong mass entry).
4. **Step 3 — Verification pass:** Operator removes the weight and closes the lid. Script verifies return-to-zero (`|weight| <= 3.0 g`) and optionally prompts for a 1 kg check weight (`|weight - 1000 g| <= 10 g`). Also tests off-center placement on one corner if desired to verify no enclosure rubbing.
5. **Step 4 — Atomic persist & fleet backup:**
   - Atomically writes `/firmware/data/calibration/nau7802.json`.
   - Logs a sanitized QC line (bin label, UTC timestamp, `zero_offset`, `calibration_factor`, noise `stddev_g`, return-to-zero error) to the bench operator's QC sheet.
   - Prints ready-to-run openBalena device environment variable commands (or writes them via operator-approved CLI workflow) to back up `NAU7802_CALIBRATION_FACTOR`, `NAU7802_ZERO_OFFSET`, and `NAU7802_GAIN` off-device.

### 4.4 Layered Runtime Calibration Precedence (Single Fleet Image)
On startup, `nau7802_calibration.py` resolves calibration in strict priority order:

| Priority | Source | Purpose |
| :--- | :--- | :--- |
| **1 (Primary)** | `/firmware/data/calibration/nau7802.json` | On-device per-bin factory calibration (survives OTA updates and cache clears). |
| **2 (Backup)** | OpenBalena per-device env vars (`NAU7802_CALIBRATION_FACTOR`, `NAU7802_ZERO_OFFSET`, `NAU7802_GAIN`) | Automatic recovery if a bin's SD card fails and is reflashed in the field. When loaded from env vars, persist a local copy to `/firmware/data/calibration/nau7802.json`. |
| **3 (Fallback)** | [CalibrationDetails.json](../../src/CalibrationDetails.json) (updated to fleet batch mean + explicit `gain`) | Safe non-zero fallback for uncalibrated dev/bench units; logs a `WARNING` that `zero_offset` is uncalibrated rather than crashing with `ZeroDivisionError`. |

### 4.5 Field Maintenance & Re-Tare Rules
- **Reboots & OTA updates:** Never auto-tare. Existing compost weight is preserved across reboots.
- **Explicit empty-bin re-tare:** Only performed when the bin is physically confirmed empty (e.g., if a user swaps to a heavier liner or zero drifts over months). Updates *only* `zero_offset` and `tared_at_utc` in `/firmware/data/calibration/nau7802.json`, leaving `calibration_factor` untouched.
- **Load cell replacement:** If a load cell or NAU7802 board is swapped on an existing bin, re-run `src/tools/calibrate_load_cell.py` and update the bin's openBalena backup environment variables.

---

## 5. Phased Implementation Plan

### Phase 1 — First-Party Chip Driver, Calibration Store & Dependency Cleanup
1. Create `src/drivers/sensors/nau7802_chip.py` implementing `NAU7802Chip`, register constants, datasheet init (`LDO=3.0 V`, `SPS=10`, `PGA_CAP_EN`, chopper off, `CALMOD_INTERNAL`, 5-sample flush), strict exception handling, and `close()`.
2. Create `src/helpers/nau7802_calibration.py` implementing schema validation, atomic JSON persistence at `/firmware/data/calibration/nau7802.json`, `gain`-consistency checks, and layered env-var / [CalibrationDetails.json](../../src/CalibrationDetails.json) resolution.
3. Protect `/firmware/data/calibration/` in [DeviceKeyManager.py](../../src/drivers/DeviceKeyManager.py) and [NetworkDriver.py](../../src/drivers/NetworkDriver.py#L365-L378).
4. Remove `pynau7802` and `[tool.uv] override-dependencies` from [pyproject.toml](../../pyproject.toml) and refresh [uv.lock](../../uv.lock).
5. Add comprehensive workstation unit tests in `src/tests/unit/sensors/nau7802_test.py` using an in-memory `FakeSMBus` covering:
   - Zero import-time hardware access (no `sys.modules` stubs needed),
   - Exact register bit sequences for reset, power-up, `LDO=3.0 V`, `Gain`, `SPS=10`, `ADC=0x30`, `PGA_PWR` cap enable, and `CALMOD_INTERNAL`,
   - I2C `OSError`/NACK propagation, `PUR`/`CALS`/`CR` timeouts, `CAL_ERROR`, and `±8,388,607` rail saturation,
   - Trimmed-mean outlier rejection and settling-window `stddev` convergence/timeout,
   - Atomic calibration persistence, corrupt JSON recovery, `gain`-mismatch guard, and openBalena env-var fallback.

### Phase 2 — Driver Wrapper, `MainController` Fixes & Script Updates
1. Refactor [NAU7802.py](../../src/drivers/sensors/NAU7802.py) to wrap `NAU7802Chip` with an injectable cross-process `/tmp/i2c1.lock` (`fcntl.flock` by default; accepts `threading.Lock` for [asyncio_migration.md](asyncio_migration.md)), trimmed-mean + settling filter, periodic/temperature-aware `CALMOD_INTERNAL`, and `kill()` resource cleanup.
2. Coordinate shared `/tmp/i2c1.lock` usage with [MLX90640.py](../../src/drivers/sensors/MLX90640.py) and [BME688.py](../../src/drivers/sensors/BME688.py) (as planned in [firmware_code_review.md](firmware_code_review.md#L82-L85)).
3. Update [MainController.py](../../src/drivers/MainController.py):
   - Remove automatic boot-time `NAU7802.TARE` ([MainController.py](../../src/drivers/MainController.py#L167-L186)).
   - Seed `startingWeight` from the initial settled weight snapshot without re-taring.
   - Replace the 6-second blind sleep and triple-read race ([MainController.py](../../src/drivers/MainController.py#L200-L204), [MainController.py](../../src/drivers/MainController.py#L338-L345)) with a single settled weight snapshot per scan.
4. Update workstation tests ([main_controller_capture_test.py](../../src/tests/unit/drivers/main_controller_capture_test.py) — removing the `PyNAU7802` import hack) and manual HIL scripts ([nauTest.py](../../src/tests/nauTest.py), [loadtest.py](../../src/tests/loadtest.py), [load_cell_test.py](../../src/load_cell_test.py), [calibrateNAU.py](../../src/tests/calibrateNAU.py)).

### Phase 3 — Guided Bench Calibration Tool & Pi 5 Hardware Validation
1. Implement `src/tools/calibrate_load_cell.py` following the §4.3 SOP and document it in [hardware-validation.md](../runbooks/hardware-validation.md).
2. With explicit user approval on a physical Raspberry Pi 5 unit, verify:
   - `AVDD` / `E+` measures `~3.00 V` (out of dropout) on 3.3 V Pi supply,
   - Noise `stddev` and settling time at `10 SPS` vs `20 SPS` with `GAIN_64` / `GAIN_128`,
   - Unplugging Qwiic/I2C raises logged errors and does **not** emit phantom `0`-count weights,
   - Rebooting with a 1 kg mass in the bin preserves the ~1000 g reading (no boot-tare wipe),
   - Running `CALMOD_INTERNAL` with a 1 kg mass in the bin preserves the ~1000 g reading,
   - Simultaneous `MLX90640` capture + `BME688` 3 s read + `NAU7802` polling completes cleanly with zero I2C errors,
   - Pilot 5–10 assembled C2 bins to confirm gain headroom and `calibration_factor` spread before calibrating the remaining fleet.

### Phase 4 — Staged Fleet Rollout & Rollback Safety
1. Run `make check` and `make test`, then build an ARM64 image via `make image`.
2. Deploy to 1–2 bench/pilot bins first and verify uploaded `/api/scan` payloads (`total_weight`, `weight_delta`) match reference weights across reboots and lid-close cycles.
3. **Rollback behavior:** Because the new per-device calibration file lives at `/firmware/data/calibration/nau7802.json` and leaves [CalibrationDetails.json](../../src/CalibrationDetails.json) untouched with the legacy `GAIN_16` constant (or retains backward-compatible structure), rolling back to an older firmware image will not misread a `GAIN_64`/`GAIN_128` factor as `GAIN_16`.
4. After bench calibration of all 50 bins, record per-bin openBalena backup environment variables and roll out the pinned image digest per [deployment.md](../runbooks/deployment.md).
