# DMI Vision V3 single-environment candidate

The 3.1.0rc6 candidate runs YOLO26n and the PP-OCRv6 Tiny worker in one CPython
3.13 environment. It uses NumPy 2.3.5, PyYAML 6.0.2 and a single OpenCV
provider, opencv-contrib-python 4.10.0.84. OCR keeps its process boundary and
starts with the runtime's interpreter. Existing configurations can still name
an explicit interpreter through `vision.ocr_python` or `--ocr-python`.
When constructing `RuntimeConfig` directly, pass `ocr_python=None` to select
the current interpreter.

The recognition worker loads preprocessing and CTC settings from the
hash-verified OCR model metadata and runs the PP-OCRv6 Tiny export through
Paddle Inference. The crop path bypasses the PaddleOCR and PaddleX model hub
initialization, which used to load PyTorch into the child through ModelScope.
The pinned dependency set, pipe protocol, FP32 CPU execution, batch size, and
local model files are shared with 3.0.1. The validated 3.0.1 wheel and connector
remain the rollback for this optimization.

The lock targets standard CPython 3.13 on macOS 14+ ARM64, Ubuntu 22.04+
x86-64 (glibc), and Windows 11 x64. Windows and Linux use official CPU PyTorch
wheels. Native test results are required before approving any target.
macOS Intel, Windows ARM64, Linux ARM64 and musl are outside this lock.
Use a regular GIL build. On Linux, the GUI-enabled OpenCV wheel may need
system libraries such as libGL and GLib. On Windows, check the Visual C++
runtime and the availability of the required camera or video backend.

## Development setup

From the repository root, with uv 0.13.8 and Python 3.13 available:

1. Download the [Ultralytics 8.4.191 PyPI wheel](https://pypi.org/project/ultralytics/8.4.191/#files).
   Run `python3 -m dmi_computer_vision.scripts.repack_v3_ultralytics PATH_TO_WHEEL`.
   The script checks the upstream and resulting SHA-256 digests and keeps
   the executable files and license text byte-for-byte. It changes the
   distribution version and substitutes a single OpenCV requirement.
2. Set `UV_PROJECT_ENVIRONMENT` and `UV_CACHE_DIR` to new absolute local paths.
   Run `uv sync --project dmi-vision-v3/single-env --python 3.13 --locked --no-build --no-install-project --group replay --compile-bytecode`.
   Omit `--group replay` for the runtime dependencies alone.
3. Use `<candidate-python> -m ensurepip` to make pip available for the
   wheel downloader. Use the candidate Python to build the unsigned wheelhouse from the
   repository root. The build downloads binary wheels for its **native**
   target and writes a new directory under `runs/V3`.

   ```sh
   <candidate-python> -m dmi_computer_vision.scripts.build_v3_single_env v3_single_venv_review
   ```

   Pass `--wheelhouse PATH` to reuse a matching native dependency wheelhouse.
   The downloader verifies the locked hashes again.

Reproduce the lock with `uv lock --check --project dmi-vision-v3/single-env`
after rebuilding the audited local Ultralytics wheel. Review all dependency
changes and rerun qualification before refreshing the lock. The V3 3.0.0
package and its two qualified environments remain the rollback reference.
Review the upstream license and distribution terms before shipping the
derived wheel or its dependencies.

## MDP package installation

The host still provisions one Python 3.13 virtual environment and supplies
its compatible `mdp_link` SDK. The staged runtime supports normal pip
installation. From the native build directory, using the host environment's
Python, the equivalent dependency installation is:

```sh
python -m pip --isolated install --no-index --find-links wheelhouse \
  --only-binary=:all: --require-hashes -r requirements.txt
python -m pip check
```

Install the companion connector using the host's supported package mechanism.
Extract the supplied `dmi-vision-v3-models.zip` and configure the recording,
output and local SENSE calibration paths. Select `dmivision-v3.vision` in Main.
Automatic block registration needs the SDK that accepts `blocks=` and `profiles=`
in `Connector`. The candidate connector example omits
`vision.ocr_python`. The real MDP installer, its accepted wheelhouse or
registry input, and connector signing and registration require host acceptance.
The native wheelhouse and unsigned connector are local qualification artifacts.

For a recorded check in the installed environment:

```sh
dmi-v3-capture --file recording.mp4 --monitor TWINS --output-dir captures \
  --detector models/best_yolo26n.pt --ocr-models models/paddle
```

## Monitor selection

Use the existing Avvia monitor field or `--monitor` to enter a monitor name or
ID. Vision looks it up at the start of each capture. With no profile, Vision
still captures in pixels. The selected name appears in `monitor_type`. Schema
v4 reports the resolved profile, detection mode, and per-display calibration
status. Full-frame detections can have `display_id: null`. SENSE and TWINS
retain their built-in behavior and schema v3.

Save a monitor profile in a JSON document such as `cab-a.json`.

```json
{
  "id": "cab-a",
  "name": "Cab A",
  "displays": [
    {"id": "main", "polygon": [[0.10, 0.12], [0.90, 0.12], [0.90, 0.88], [0.10, 0.88]]}
  ],
  "primary_display_id": "main"
}
```

```sh
dmi-v3-register-monitor --database monitor-profiles.sqlite3 cab-a.json
```

Coordinates are fractions of the captured image. Use distinct display IDs and
non-overlapping polygons for a multi-display profile. An empty display list
lets Vision propose boundaries from the recording. Keep the profile ID
when renaming it or revising its layout. The connector reads
`vision.profile_database` relative to its configuration file. Set
`vision.monitor_override` only for a host that cannot send the monitor name
through Avvia. The override applies to that connector instance's existing
Avvia action. Dynamic picker behavior requires testing in Main.

## Managed calibration

The connector reads managed calibrations from `vision.profile_database`.
Configure `vision.calibration_setup` with the current setup, camera and lens
IDs, `source_id`, native `resolution`, `crop` (or null), `zoom`, and the
physical frame's ID, origin, and axis directions. Source IDs use the actual
capture source, such as `camera:0`. Use the same setup values when enrolling
the calibration through `CalibrationStore.save`.

Enroll four well-spread, stationary landmarks fixed to the physical reference.
Vision checks them in each sampled frame before supplying millimetres. Use
`CalibrationStore.invalidate` when the physical origin, lens settings, or
mount changes in a way that cannot be verified in the image. Align the setup
configuration with the actual hardware before enrolling again.

`vision.alignment_change_threshold_mm` defaults to 5 mm. The independent
accuracy gate remains 3 mm and can require revalidation for smaller shifts.
Pixels remain available while evidence for a display is missing or stale.
Set `vision.legacy_sense_fixed_setup` to true only for the approved fixed
SENSE setup when using its legacy matrix. On the recorded CLI, use
`--legacy-sense-fixed-setup` with `--sense-calibration`.

## Calibration Manager

The unsigned connector archive includes the Calibration Manager, its local
HTML Canvas interface, and a loopback launcher. The native wheelhouse includes
the locked web dependencies. Install the wheelhouse using the pip procedure
above. For development, add `--extra calibration-tool` to the locked uv sync.

With the connector archive extracted, run from its root using the connector's
Python 3.13 environment:

```sh
python -m mdp_connectors.DmiVisionV3.calibration_tool --config /path/to/connector.json --port 8765
```

Open `http://127.0.0.1:8765/` and stop the process with Ctrl+C. The manager
reads `vision.calibration_setup` and resolves the model and SQLite paths from
the same configuration used by Avvia. Uploaded images can be inspected at
different sizes. To save a calibration, use images from the configured
source at its native resolution. Use a separate config and
database for practice or regression tests. Use a registered monitor's name or
ID with Avvia. The existing SENSE and TWINS names remain legacy selectors.

1. Upload native PNG or JPEG camera frames from the same fixed setup. Start
   with three different UI screens. The tool uses YOLO26n, PP-OCRv6 Tiny and the
   V3 template matcher without opening a camera. Uploaded frames and draft
   points are session data. The profile and calibration revisions persist in SQLite.
2. Load a monitor profile by name or ID, or mark the display corners in perimeter
   order and save its boundary. Mark each display separately for a two-display
   profile and select the display being calibrated.
3. Select detected centres, refine their native pixel coordinates as needed, and
   enter the measured X and Y in the configured physical frame. A starting split
   is eight fit points and four independent checks, spread across the display.
   The fit requires at least four points and the check set at least three. Keep
   checks inside the fit hull and measure different locations across all images.
4. Mark four stationary, distinctive landmarks on the measured plane, visible in
   every measurement frame. Confirm the setup, then choose the maximum evaluation
   error and run the evaluation. The tool shows mean, median, RMSE, maximum and
   individual errors. The default **5 mm evaluation limit** is separate from the
   **3 mm operational accuracy gate** and the configurable alignment-change
   threshold. An evaluation above 3 mm stays in history and cannot supersede an
   operational calibration. Failed evaluations never activate. A saved operational
   calibration is still subject to the source, layout and alignment checks in Avvia.

The local tool accepts up to 12 images per process, up to 9 megapixels and
16 MiB per upload, and up to 100 correspondences per evaluation. It uses
in-process state intended for one operator. Stop and restart to clear loaded
images and drafts.

### MDP external-tool launcher

The available protocol-v1 MDP Link SDK documents connector actions and file
delivery. The external-tool registration adapter needs the current Main and
SDK versions, the external-tool specification and one working example package.
Confirm the manifest fields, entry command, interpreter selection and working
directory, shared settings and persistent path, host-assigned ports, readiness,
URL routing and authentication, stop semantics, signing and dependency
installation. The Calibration Manager accepts uploaded images.
The application serves its own assets offline and the loopback launcher exposes
`GET /health` for local checks. Host registration and launch require validation
against the actual MDP contract before integration.

## Qualification

- On each native target, run the locked sync with builds disabled. Build its
  wheelhouse, install it into a fresh Python 3.13 environment using the offline
  command above, and run `pip check`. Confirm that `opencv-contrib-python`
  alone owns `cv2`, that Torch is a CPU build on Linux and Windows, and that
  Torch, Paddle, OpenCV and PyYAML import successfully.
- From the repository root, run
  `<candidate-python> -m dmi_computer_vision.scripts.v3_single_env_replay v3_single_venv_native --paced-repeats 5`.
  This checks the six frozen inputs against the accepted V3 results, verifies
  the SENSE projection and TWINS null millimetres, and records 30 paced trials.
  For a release-to-release comparison, run the archived implementation on the
  same host with the same recordings, settings and a fresh run ID. The
  `--qualified` option verifies and selects the two preserved environment locks
  for offline checks. Compare
  detector, OCR and template stage p95 and end-to-end p95. Review changes over
  10%, late or dropped samples, worker reinitialization and cold startup
  separately. For startup comparisons, record whether Python bytecode and
  the model and font caches were already present. A platform without a
  qualified timing baseline needs its own recorded measurements.
- Run the existing offline V3 suite and the installed-wheel connector checks.
  Verify exact text, including leading zeros and punctuation, known icon
  names, unfamiliar white/yellow/red crop enrollment, and accepted geometry
  to within two pixels. Verify that the default OCR worker launches the
  same interpreter, the explicit interpreter option still works, and an
  environment path containing spaces works.
- Exercise the native pipe implementation with cancellation, a deadline, and
  a successful worker restart. Use a mocked MDP host to check recorded
  SENSE/TWINS Avvia, JSON and preview delivery, all Verifica modes, cancellation,
  concurrent Start, link loss and announcement failure. Repeat the recorded
  host checks using Main's actual package installer once host acceptance is
  authorized.

If binary availability or installation blocks a target, retain the qualified
3.0.0 rollback and report the unsupported host. An upstream Ultralytics wheel
that supports a single OpenCV provider could replace the local wheel after
the same qualification. A model or OCR engine replacement requires a
separate implementation decision.
