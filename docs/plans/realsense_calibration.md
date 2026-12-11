# Intel RealSense D401 Capture Refactoring & Extrinsic Calibration Plan

## 1. D401 Hardware Architecture & Physical Budget

The Intel RealSense **D401** OEM module (the core stereo module packaged inside the **D405** close-range camera) differs fundamentally from standard D400 cameras (D415/D435/D455). Every firmware and mechanical decision inside the compost bin lid depends on four hardware properties:

| Property | D401 Specification | Implication Inside Closed Compost Bin |
| :--- | :--- | :--- |
| **Stereo Imagers** | Dual OmniVision **OV9782** 1 MP (`1280×800`) global-shutter color sensors, **18 mm** baseline, **87° × 58°** FOV | Global shutter eliminates motion blur, but strobes if LEDs use fractional PWM dimming (`~1.2 kHz` on SK6812). |
| **Projector & Optics** | **Passive stereo — NO IR projector**, integrated **IR-cut filters** | Stereo matching relies **100% on visible-light texture** from the 16-pixel SK6812 RGBW ring ([LEDDriver.py](../../src/drivers/sensors/LEDDriver.py#L132-L133)). |
| **RGB Pipeline** | **No separate RGB sensor**; left OV9782 feeds the D4 ASIC ISP (`device.query_sensors()` exposes one `Stereo Module`) | Zero baseline parallax between RGB and Depth, **but** exposure/gain settings govern both 2D RGB quality and 3D stereo SNR simultaneously. |
| **Operating Range & Min-Z** | Ideal range **`70–500 mm`** (`0.1 mm` default `depth_units`, `~0.5 mm` accuracy). Min-Z: **`55 mm`** at `640×480`, **`70 mm`** at `848×480`, **`100 mm`** at `1280×720` | Empty floor at `~12 in` (`305 mm`) and 4-inch pile height (`~8 in` / `203 mm` range, or down to `~4 in` / `102 mm` lens clearance) sit squarely inside the native sweet spot **without** Advanced Mode `Disparity Shift`. |

---

## 2. Root Cause: Why Captured `.ply` Meshes Focus "Clear Off in the Distance"

In [RealsenseCamera.py](../../src/drivers/sensors/RealsenseCamera.py#L312-L314) and [RealsenseCamera.py](../../src/drivers/sensors/RealsenseCamera.py#L362-L372), the driver aligns a single raw depth frame and dumps it directly via `points.export_to_ply()`:

```python
aligned_frames = self.realsense_align.process(frames)
depth_frame = aligned_frames.get_depth_frame()
color_frame = aligned_frames.get_color_frame()
...
self.realsense_pointcloud.map_to(color_frame)
points = self.realsense_pointcloud.calculate(depth_frame)
points.export_to_ply(file_names["topologyMap"], color_frame)
```

Three compounding behaviors in this 6-line path displace the Streamlit 3D viewer's camera pivot meters away from the compost pile:

1. **Zero depth clipping (`rs.threshold_filter` is absent) lets far stereo-mismatch outliers blow up the `.ply` bounding box:**
   - Inside an enclosed bin, specular glare from the white LED ring off wet food scraps, plastic liner bags, or smooth bin walls produces false stereo matches near zero disparity ($d \to 0$).
   - Because $Z = \frac{f \cdot B}{d}$, a 1-pixel false correspondence maps to **`Z = 2.0 m – 6.55 m`** (`uint16` max `65535` at D401's `0.0001 m` scale).
   - `points.export_to_ply()` (`librealsense/src/archive.cpp`) skips only `z == 0` vertices; every non-zero outlier vertex is written to `depth_*.ply`.
   - Standard 3D viewers (Plotly `Mesh3d`, Three.js, PyVista, Trimesh) initialize their camera orbit target to the **axis-aligned bounding-box (AABB) midpoint** $(\min + \max)/2$. When real compost vertices occupy $Z \in [-0.32\text{ m}, -0.20\text{ m}]$, **even 5 rogue outlier pixels at $Z = -5.0\text{ m}$ move the viewer's focus point to $Z \approx -2.6\text{ m}$ in empty space** and pull the default zoom back to a 5-meter frustum.
2. **Camera-centric coordinate origin (`(0, 0, 0)` is the lid lens, not the compost bed):**
   - `export_to_ply()` outputs vertices as `(x, -y, -z)` in meters relative to the **left OV9782 optical center**. The compost surface sits ~20–31 cm away along $-Z$, plus any lateral $(X, Y)$ offset and tilt from how the D401 sits in the lid. Any viewer configured to orbit world origin `(0, 0, 0)` pivots around the lid camera rather than the compost surface.
3. **Unfiltered single-frame triangulation creates floating wall shards:**
   - `points.export_to_ply()` triangulates adjacent grid pixels using a hardcoded `0.05 m` (`5 cm`) edge threshold on a **single raw frame** with no spatial or temporal denoising and no vertex normals (`option_ply_normals = false`). Clusters of noisy glare pixels along bin walls within 5 cm of one another form detached floating triangles that survive basic vertex inspection and skew centroid math.

---

## 3. Code Review Findings

### Summary Matrix

| Severity | Area | Location | Finding |
| :---: | :--- | :--- | :--- |
| **High** | **3D Mesh Accuracy** | [RealsenseCamera.py](../../src/drivers/sensors/RealsenseCamera.py#L312-L314), [L362-L370](../../src/drivers/sensors/RealsenseCamera.py#L362-L370) | No `rs.threshold_filter` (`0.07–0.45 m`), no disparity-domain spatial/temporal filtering, single-frame capture, and `rs.align` runs *before* depth filtering. |
| **High** | **2D RGB & Stereo Exposure** | [RealsenseCamera.py](../../src/drivers/sensors/RealsenseCamera.py#L220-L253), [L354-L360](../../src/drivers/sensors/RealsenseCamera.py#L354-L360) | Full-frame Auto-Exposure lacks a central `auto_exposure_roi`, causing bright upper bin walls to under-expose dark low-albedo compost (`~5–12%` reflectance) and starve passive stereo texture. |
| **Medium** | **FOV Coverage & Preset** | [RealsenseCamera.py](../../src/drivers/sensors/RealsenseCamera.py#L79-L81), [L149-L162](../../src/drivers/sensors/RealsenseCamera.py#L149-L162) | `640×480` (4:3) crops horizontal FOV from `87°` to `~69°` (`~11 in` width at `8 in` pile distance vs `~15.2 in` at `848×480`) and coarsens Z steps by `~25–30%`. `rs.option.visual_preset` (`High Accuracy`) is never set. |
| **Medium** | **Depth Visualization** | [RealsenseCamera.py](../../src/drivers/sensors/RealsenseCamera.py#L57-L62), [L310](../../src/drivers/sensors/RealsenseCamera.py#L310) | Hardcoded `alpha=0.03` ignores `get_depth_scale()`. At `0.1 mm` scale, the entire 4-inch pile range (`203–305 mm`) spans only 30/255 levels (`61..91`), and invalid `z=0` pixels map to dark blue `(0, 0, 128)`. |
| **Medium** | **Persistence Safety** | [RealsenseCamera.py](../../src/drivers/sensors/RealsenseCamera.py#L65-L68), [L300-L319](../../src/drivers/sensors/RealsenseCamera.py#L300-L319), [L351-L392](../../src/drivers/sensors/RealsenseCamera.py#L351-L392) | Non-atomic writes directly to `../data/`. If attempt 1 fails mid-export, partial `.ply`/`.jpg` files leak permanently into `/firmware/data` because `MainController` only receives `{"error": ...}`. |
| **Medium** | **USB Reset & Power/Heat** | [RealsenseCamera.py](../../src/drivers/sensors/RealsenseCamera.py#L254-L295), [MainController.py](../../src/drivers/MainController.py#L332-L343) | `_hardware_reset_and_wait()` returns immediately when USB descriptor enumerates, racing Linux `uvcvideo` `/dev/video*` node readiness. `LEDMode.CAMERA` (`~5 W`) stays on for the full 8 s audio recording instead of turning off when cameras finish. |
| **Low** | **Observability & Hygiene** | [RealsenseCamera.py](../../src/drivers/sensors/RealsenseCamera.py#L129), [L436-L459](../../src/drivers/sensors/RealsenseCamera.py#L436-L459), [realsenseTestLeds.py](../../src/tests/realsenseTestLeds.py#L27) | Zero depth-quality telemetry to detect lens condensation/splatter; hardcoded `../data/` CWD path; dead/buggy `_exportRGBD()` (swaps R/B, slow Python loops); broken `LEDDriver()` signature in `realsenseTestLeds.py`. |

### Key Technical Details

1. **Filter Ordering vs. `rs.align(rs.stream.color)` ([RealsenseCamera.py](../../src/drivers/sensors/RealsenseCamera.py#L366)):**
   - `librealsense` spatial, temporal, and disparity filters rely on the native stereo raster geometry. Running `rs.align` *first* interpolates across depth discontinuities (creating "veil" / staircase points between foreground compost and the bin wall) and prevents temporal accumulation across frames.
   - Because D401 derives `color` and `depth` from the **same left OV9782 imager** at matching `848×480` resolution, `pointcloud.map_to(color_frame)` + `pointcloud.calculate(filtered_depth_frame)` maps exact UV colors without running `rs.align` on the 3D mesh. Reserve `rs.align` strictly for generating pixel-matched 2D `depthImage.jpg` *after* the post-processing chain completes.
2. **Illumination Metering & Warmup Timing ([RealsenseCamera.py](../../src/drivers/sensors/RealsenseCamera.py#L354-L361)):**
   - `_configure_sensor_options(profile)` runs *after* `pipeline.start()`, so the first buffered USB frames still carry pre-configuration exposure/white-balance state.
   - Under a lid-mounted LED ring, $1/r^2$ falloff makes upper bin walls 4×–9× brighter than dark compost 12 inches below. Without setting an `auto_exposure_roi` on `sensor.as_roi_sensor()`, the OV9782 AE loop exposes for the bright walls and crushes shadow detail in the compost bed—directly degrading stereo matching fill rate.
   - **Never dim `LEDMode.CAMERA` via NeoPixel PWM** (e.g., `brightness < 1.0` or `W < 255`): SK6812's `~1.2 kHz` PWM beats against OV9782's global shutter at `< 2 ms` exposures, causing severe frame-to-frame banding/flicker. Keep LEDs at `100%` DC duty `(0, 0, 0, 255)` during capture and control brightness via camera exposure or a physical matte diffuser.
3. **Stream Resolution Trade-Off (`640×480` vs. `848×480` vs. `1280×720`):**
   - Because the D4 ASIC searches a fixed `126`-pixel disparity window ($\text{Min-Z} = \frac{18\text{ mm} \times f_x}{126}$), `1280×720` pushes `Min-Z` out to `100 mm` (`3.94 in`)—risking `z = 0` blind spots on tall pile peaks—while `640×480` crops horizontal FOV to `~69°` and coarsens depth precision by `~25–30%`. **`848×480`** captures the full `87°` horizontal FOV (`~15.2 in` width at `8 in` pile distance, `~22.8 in` at `12 in`) with `< 0.5–1 mm` filtered RMS noise while keeping `Min-Z` at `70 mm` (`2.76 in`).

---

## 4. Part 1 — Driver Refactoring Specification

### Capture & Filtering Pipeline

```mermaid
flowchart LR
    Start["pipeline.start(848x480 @ 30fps)"] --> Opts["Configure Stereo Module: High Accuracy, Manual WB, Central AE ROI"]
    Opts --> Warm["Flush 20-24 Warmup Frames (or until actual_exposure stabilizes)"]
    Warm --> Accum["Capture 6 Consecutive Framesets"]
    Accum --> Filt["Per-Frame Filter Chain: Threshold(0.07-0.45m) -> Depth2Disp -> Spatial -> Temporal -> Disp2Depth"]
    Filt --> Crop["Mask Cylindrical Bin-Wall XY Frustum & Apply Rigid SE(3) Floor-Leveling Transform"]
    Crop --> PLY["Atomic Binary PLY Export (Floor-Centered (0,0,0), <=18mm Edge Cap + Normals)"]
    Filt --> Align2D["rs.align(color) -> Physical Window [0.08-0.38m] Jet Colormap"]
    Align2D --> JPG["Atomic JPEG Writes (848x480 colorImage + depthImage) & Log ROI Fill-Rate"]
```

### Concrete Code Changes for `RealsenseCamera.py` & `MainController.py`

1. **Configure D401 Short-Range Options & Central AE ROI on `first_depth_sensor()`:**
   - Set default stream geometry to **`848×480 @ 30 fps`** (with optional `REALSENSE_WIDTH` / `REALSENSE_HEIGHT` env overrides).
   - Explicitly select the **`High Accuracy`** visual preset on `device.first_depth_sensor()` so low-confidence specular matches on plastic bin walls are rejected by the D4 ASIC rather than emitted as outliers.
   - Query and cache `depth_scale = depth_sensor.get_depth_scale()` during session setup instead of assuming `0.1 mm`.
   - Restrict Auto-Exposure metering to the central **55% × 55%** of the frame (`roi_sensor = depth_sensor.as_roi_sensor()`) so AE meters the dark compost pile rather than the LED-lit upper rim:
     ```python
     w, h = self.camera_width, self.camera_height
     margin_x, margin_y = int(w * 0.225), int(h * 0.225)
     roi = rs.region_of_interest()
     roi.min_x, roi.max_x = margin_x, w - margin_x
     roi.min_y, roi.max_y = margin_y, h - margin_y
     depth_sensor.as_roi_sensor().set_region_of_interest(roi)
     ```

2. **Replace Single-Frame Raw Capture with a 6-Frame Disparity Filter Chain:**
   - Compost is stationary after lid closure. After `20–24` warmup frames (`~0.75 s`), push **`6` consecutive depth frames** (`~0.20 s`) through `librealsense` native C++ post-processing blocks **before** alignment:
     - `rs.threshold_filter(min_dist=0.07, max_dist=0.45)` — eliminates all `> 0.45 m` flying-pixel outliers (even accounting for corner slant/tilt on a `~0.305 m` bin depth) and `< 0.07 m` near-MinZ artifacts.
     - `rs.disparity_transform(True)` — transforms depth to disparity ($1/Z$) where stereo uncertainty is linear.
     - `rs.spatial_filter()` — `smooth_alpha=0.5`, `smooth_delta=20`, `magnitude=2`, `hole_fill=1` (conservative 2-pixel hole fill; avoid aggressive hole filling that bridges air gaps with synthetic volume).
     - `rs.temporal_filter()` — `smooth_alpha=0.4`, `smooth_delta=20`, `persistence_control=3` (valid in 2 of last 4 frames). Instantiate filter objects **fresh per capture** so stale state from a previous lid closure never bleeds into a new deposit.
     - `rs.disparity_transform(False)` — converts filtered disparity back to metric depth.

3. **Center & Sanitize `.ply` Mesh Generation in Floor-Leveled `(0, 0, 0)` Coordinates:**
   - Replace opaque `points.export_to_ply()` with a vectorized NumPy mesh builder (`points.get_vertices()` + RGB buffer, pure `numpy`, zero new dependencies):
     - **Frustum / Radial XY Wall Masking:** Drop vertices outside the physical bin interior radius $R_{\text{bin}}$ (or configurable XY bounds) so shiny upper walls and lid rims are excluded from the topology mesh.
     - **Tighter Triangle Edge Threshold (`18 mm` vs `librealsense`'s `50 mm`):** Only emit a grid triangle `(v0, v1, v2)` when all three vertices are valid and $\max(\|v_0-v_1\|, \|v_1-v_2\|, \|v_2-v_0\|) \le 0.018\text{ m}$, eliminating stretched "curtain" polygons across pile edges, and compute smooth per-vertex normals.
     - **Rigid $SE(3)$ Floor-Leveled `(0, 0, 0)` Coordinate Frame:**
       - Apply the calibrated rigid Euclidean transform $\mathbf{p}_{\text{bin}} = R\,\mathbf{p}_{\text{cam}} + \mathbf{t}$ (`R ∈ SO(3)`, Section 5) so **`(0, 0, 0)` is the center of the empty bin floor and $+Z$ points straight up (`0.000 m` empty floor → `~0.102 m` for a 4-inch pile)**. Because $(R, \mathbf{t})$ is a pure rigid rotation + translation, pairwise 3D distances, surface areas, and volumes suffer **zero metric distortion** while lid-hinge tilt bias (`~17 mm` false slope at `4°` tilt) is removed completely.
       - **Uncalibrated Fallback:** If `/firmware/data/calibration/realsense_extrinsics.json` does not exist yet on a bin, flip camera $-Z \to +Z$ (up) and subtract the clipped vertex median `(median_x, median_y, median_z)` so uncalibrated scans still open centered and right-side-up in Streamlit.
       - *Complementary Streamlit UI hardening (`CompostBinServer`):* Setting the Streamlit 3D camera `center` / `lookAt` to `np.median(vertices, axis=0)` after `[2%, 98%]` percentile clipping also fixes rendering for historical raw-coordinate `.ply` scans already stored on the server.

4. **Make `depthImage.jpg` Scale-Aware Across the Physical Bin Window:**
   - Replace `_scale_depth_to_uint8(depth_image, alpha=0.03)` with metric window normalization using `depth_scale`:
     - Map valid depths in `[0.08 m, 0.38 m]` linearly across Jet LUT indices `[1..255]` (`~1.2 mm` per color step across the active compost zone instead of compressing 4 inches into 30 gray levels).
     - Paint invalid (`z == 0` or out-of-window) pixels pure black `(0, 0, 0)` so diagnostic reviewers can immediately distinguish optical dropouts/fogging from valid near-range material.

5. **Atomic File Persistence, Fast LED Turn-Off & Health Telemetry:**
   - **Transactional staging:** Write `.tmp_<pid>_color.jpg`, `.tmp_<pid>_depth.jpg`, and `.tmp_<pid>_mesh.ply` inside `data_dir` (injected `Path("../data")` parameter rather than hardcoded relative strings), verify `st_size > 0` on all three, and atomically commit via `os.replace()`. In `except`/`finally`, `unlink(missing_ok=True)` any remaining `.tmp_*` files so failed retries never leak multi-megabyte orphans into `/firmware/data`.
   - **Turn off `LEDMode.CAMERA` as soon as cameras finish:** In [MainController.py](../../src/drivers/MainController.py#L337-L343), transition `LEDDriver` from `CAMERA` (`~5 W` full white) to `PROCESSING` as soon as `Realsense.CAPTURE` and `MLX90640.CAPTURE` clear, rather than waiting up to `8 s` for `SoundController.RECORD`.
   - **Post-reset UVC settle & targeted reset:** In `_hardware_reset_and_wait()`, add a `0.5 s` post-enumeration settle delay (and verify `dev.query_sensors()`) after `query_devices()` detects the re-enumerated D401 so `pipeline.start()` does not race Linux `uvcvideo` device-node binding.
   - **ROI Fill-Rate Health Metric:** Compute `valid_roi_ratio` (fraction of central-ROI pixels with valid depth in `[0.07 m, 0.45 m]`) and `median_depth_m`. Log a warning when `valid_roi_ratio < 0.50` (indicating lens condensation, food splatter, or LED failure) and optionally surface a `REALSENSE_HEALTH` device tag via `BalenaTagReporter` if chronic.
   - **Cleanup:** Delete dead `_exportRGBD()` and `self.realsense_colorizer`, replace `fileName.split(".")` with `os.path.splitext`, and pass `isBootFromUpdate=False` + drain `Pipe.recv()` in [realsenseTestLeds.py](../../src/tests/realsenseTestLeds.py#L25-L39).

### System & Contract Impact Statement

> [!IMPORTANT]
> **Confirmed Contract & System Boundaries (per [AGENTS.md](../../AGENTS.md) & [scan-upload.md](../protocols/scan-upload.md)):**
> - **Server Contract (`POST /api/scan`):** Multipart field names (`colorImage`, `depthImage`, `heatmapImage`, `topologyMap`), file count, and `<kind>_YYYY-MM-DD--HH-MM-SS.<ext>` filenames remain **100% unchanged**. Confirmed media geometry: **`848×480`** JPEGs and **rigid $SE(3)$ floor-leveled `(0, 0, 0)`** binary `.ply` meshes (`+Z` = pile height in meters above the bin base, with median-centered fallback prior to extrinsic taring).
> - **Persistent Data (`/firmware/data`):** Atomic `.tmp` + `os.replace()` prevents orphan file leaks; `/firmware/data/calibration/realsense_extrinsics.json` must be added to protected paths alongside `bme688_state.txt` and `api_credentials.json`.
> - **Hardware / Container / Bluetooth / Fleet:** No `Dockerfile`, `uv.lock`, or BLE GATT changes required (`pyrealsense2` + `librealsense2.so.2.57` and `numpy` already provide all filters).

---

## 5. Part 2 — Assembly Calibration: Empty-Bin Extrinsic Floor Tare

### 5.1 Why Zero Intrinsic / EEPROM Camera Re-Calibration Is Needed

D401 OEM modules ship factory-calibrated in air inside a rigid steel stiffener frame. Because the lid uses a **flat, clear, thin, parallel protective polycarbonate sheet placed directly against the D401 optics**, **neither Intel's multi-pose OEM Calibration workstation nor ASIC EEPROM On-Chip/Tare overwrites are required**:

1. **Negligible & self-canceling refraction:** Through a flat parallel polycarbonate sheet ($n \approx 1.58$, thickness $t \approx 1–2\text{ mm}$), Snell's law shifts apparent axial depth by $\Delta Z = t(1 - 1/n) \approx 0.37\text{–}0.73\text{ mm}$, with only `~0.1 mm` center-to-edge variation across a `35°` half-angle. Because that sub-millimeter offset applies equally to the empty floor (`~305 mm`) and the compost pile (`~203 mm`), subtracting the extrinsic floor baseline cancels it out automatically.
2. **Preserved stereo rectification:** Both OV9782 imagers view the scene through the same coplanar polycarbonate sheet, so vertical ($y$) ray displacement is identical between left and right views and epipolar stereo matching remains intact.
3. **Mechanical assembly hygiene:** Ensure mounting screws fasten the D401 onto coplanar bosses without twisting the steel stiffener, and keep an **opaque foam gasket/light baffle** between the SK6812 LED ring and the polycarbonate window so white LED light cannot pipe laterally through the sheet into the lenses.

### 5.2 Extrinsic Floor Plane & Centering Tare Protocol (`/firmware/data/calibration/realsense_extrinsics.json`)

Even with untouched factory D401 intrinsics, lid hinge tolerances and mounting stack-up introduce `2°–5°` of pitch/roll tilt (`4°` tilt = `17 mm` of false slope across a `250 mm` bin floor) and `5–20 mm` of $(X, Y, Z)$ offset relative to the bin center. A **2-second software-only extrinsic tare**—requiring **zero manual distance measurements** and **zero EEPROM writes**, and runnable automatically during the empty-bin lid closure of `NAU7802` load-cell zeroing—eliminates all three offsets:

1. **Capture Closed Empty Bin:**
   - Turn on `LEDDriver.CAMERA` (`(0, 0, 0, 255)`), flush `24` warmup frames (`848×480`, central AE ROI), and run the 6-frame filtered capture (`threshold(0.07, 0.45)` → `disparity` → `spatial` → `temporal` → `depth`).
2. **Extract Floor ROI & Fit Reference Plane via RANSAC + SVD:**
   - Crop to the central floor ROI (e.g., central `50% × 50%` of pixels so vertical bin sidewalls are excluded) and collect all valid non-zero 3D points $\mathbf{p}_i = (x_i, y_i, z_i)$ within `[0.07 m, 0.45 m]`.
   - Run RANSAC (`inlier_threshold = 0.004 m` / `4 mm`, `100` iterations) followed by least-squares SVD refinement on the inliers to fit the floor plane $\hat{n} \cdot \mathbf{p} + d = 0$ (orienting $\hat{n}$ toward the camera).
   - Compute:
     - **`floor_distance_m`** $= |d|$ (auto-measured perpendicular distance from D401 optical origin to the bin base — no ruler required),
     - **Rotation matrix $R \in SO(3)$** rotating $\hat{n} \to +Z_{\text{bin}} = (0, 0, 1)$,
     - **Floor center $\mathbf{c} = (c_x, c_y, c_z)$** (median of inlier points, or center of the fitted bin floor footprint) and translation $\mathbf{t} = -R\,\mathbf{c}$.
3. **Run the Bare-Floor Health & Texture Gate (Section 5.3 below):**
   - Only accept the tare if all four geometric health checks pass.
4. **Persist & Apply Transform at Runtime:**
   - Atomically write `{ "R": ..., "t_m": ..., "floor_distance_m": ..., "tilt_deg": ..., "valid_roi_ratio": ..., "inlier_ratio": ..., "plane_rms_mm": ..., "calibrated_at_utc": ... }` to `/firmware/data/calibration/realsense_extrinsics.json` (plus an optional compact OpenBalena backup tag, mirroring the load-cell backup tag pattern).
   - Transform every subsequent scan's vertices by $\mathbf{p}_{\text{bin}} = R\,\mathbf{p}_{\text{cam}} + \mathbf{t}$ so:
     1. Every `.ply` mesh opens **horizontally level and centered at `(0, 0, 0)`** in Streamlit.
     2. Every vertex's $Z_{\text{bin}}$ coordinate directly reports **true compost pile height in meters above the bin base** (`0.00 m` empty → `~0.10 m` at 4 inches).

### 5.3 Bare-Floor Health Check: Validating Whether a Textured Paper Sheet Is Needed

Because the D401 is a **passive visible-light stereo camera (no IR dot projector)**, a smooth, uniform, or glossy empty bin floor can starve the stereo matcher of visual contrast or act like a mirror reflecting the 16 white LEDs (producing virtual stereo matches at `~2×` floor distance `≈ 0.61 m`, which `threshold_filter(0.07, 0.45)` zeroes out).

Evaluate these **four automated metrics** on the central floor ROI immediately after running the empty-bin tare on a bare bin base:

| Health Metric | Formula / Definition | `PASS` (Bare Bin Base Works Natively) | `FAIL` Signature & Meaning |
| :--- | :--- | :---: | :--- |
| **`valid_roi_ratio`** | $\dfrac{N_{\text{valid }(0.07\le Z\le 0.45)}}{N_{\text{total floor ROI pixels}}}$ | **`>= 0.85`** *(85%+ floor fill)* | **`< 0.85`** *(often `< 0.60` on blank/glossy plastic)*: Passive stereo dropped out (`z = 0` holes) or hit virtual LED mirror reflections clipped by `0.45 m`. |
| **`inlier_ratio`** | $\dfrac{N_{\text{RANSAC inliers }(\|\text{err}\|\le 4\text{ mm})}}{N_{\text{valid}}}$ | **`>= 0.85`** | **`< 0.85`**: False stereo matches from specular glare spikes or debris left on the floor. |
| **`plane_rms_mm`** | $\sqrt{\frac{1}{N_{\text{inliers}}}\sum (\hat{n}\cdot\mathbf{p}_i + d)^2} \times 1000$ | **`<= 2.0 mm`** | **`> 2.0 mm`**: Noisy disparity chatter from low floor contrast, or optical distortion/condensation on the polycarbonate window. |
| **`floor_distance_m` & `tilt_deg`** | $\|d\|$ and $\arccos(\hat{n}_z)$ | **`0.25–0.36 m`** (`~12 in ± 2 in`) & **`<= 12°`** | **Out of bounds**: Bin is not actually empty (e.g., calibration weight or compost inside) or lid is ajar. |

#### Decision Procedure to Determine If Manufacturing Needs a Paper Insert

Run the extrinsic floor tare **once on an empty assembled bin (e.g., `aidan-dev-local`) with the bare bin base**:

1. **All 4 checks `PASS` (`valid_roi_ratio >= 0.85`, `inlier_ratio >= 0.85`, `plane_rms_mm <= 2.0 mm`, `floor_distance_m ≈ 0.305 m`):**
   - **No textured paper sheet is needed.** The bare bin base has sufficient surface micro-texture under the white LEDs, and your polycarbonate window introduces no measurable distortion. Run production extrinsic tares directly against the empty bare bin.
2. **Fails on `valid_roi_ratio < 0.85`, `inlier_ratio < 0.85`, or `plane_rms_mm > 2.0 mm`:**
   - Lay a **thin (`~0.1 mm`) flat matte high-contrast random-pattern paper sheet** onto the empty bin floor and re-run the exact same tare:
     - **If it now `PASS`es:** The bare bin floor is too featureless/glossy for passive stereo. Include the drop-in matte paper sheet during the 2-second assembly tare (at `0.1 mm` thickness, zero height offset adjustment is needed), then remove the sheet when finished.
     - **If it still `FAIL`s even with the matte sheet:** Stop and inspect the lid hardware for LED light-piping glare inside the polycarbonate sheet (missing foam baffle), smudges/protective film left on the polycarbonate, or twisted D401 mounting screws.

---

## 6. Remote Validation Without Physical Lid Access (`aidan-dev-local`)

Because [LidSwitch.py](../../src/drivers/sensors/LidSwitch.py#L42-L46) holds an exclusive `gpiod` lock on GPIO 17 and [LEDDriver.py](../../src/drivers/sensors/LEDDriver.py#L87-L89) continuously writes `(0, 0, 0, 0)` to `/dev/spidev0.0` every `100 ms` while idle, include two zero-port local diagnostic hooks for authorized openBalena Local Mode testing (following [development.md](../runbooks/development.md)):

1. **In-Container `SIGUSR1` End-to-End Scan Trigger ([MainController.py](../../src/drivers/MainController.py#L205-L216)):**
   - Register a `SIGUSR1` flag in `MainController` so `balena-engine kill -s USR1 <app-container-id>` over authenticated host SSH triggers the full `collectData()` → `LEDDriver.CAMERA` → `RealsenseCam` → `AsyncPublisher` → `POST /api/scan` flow without physical lid actuation, rendering the new `.ply` mesh live in Streamlit.
2. **Database-Free Bare-Floor Diagnostic CLI (`src/tools/realsense_diag.py`):**
   - Standalone CLI runnable in Local Mode (with `main.py` paused) that drives `LEDDriver` white, executes one 6-frame filtered capture + RANSAC floor-plane fit, and prints `valid_roi_ratio`, `inlier_ratio`, `plane_rms_mm`, `floor_distance_m`, `tilt_deg`, and vertex bounding-box `[min, median, max]` without creating database scan records.
