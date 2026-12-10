# DMI Vision V3.1 integration handoff

The outer archive is a portable handoff for review. The MDP connector root is
`connector/`. It contains the protocol-v1 manifest and its existing connector
entry point. The Calibration Manager can run locally from the same directory.

## Archive contents

- `connector/` contains the unsigned connector, Avvia, Ferma and Verifica
  blocks, Calibration Manager and its offline assets.
- `connector/models/` contains the verified YOLO26n checkpoint and the
  PP-OCRv6 Tiny inference export.
- `wheelhouse/` and `requirements.txt` provide the complete hash-checked
  offline pip recipe for CPython 3.13 on macOS ARM64.
- `source/` contains the installable runtime source. `lock/` contains
  `uv.lock` and the matching project definition for the approved resolution.
- `config/` contains a connector example and a monitor profile example.
- `OPERATOR.md` explains the calibration workflow. `validation/` contains the
  qualification report and evidence. `SHA256SUMS` covers the shipped files.

## Local installation and review

Extract the archive into a directory with space for the wheelhouse and Python
environment. Open a terminal in the extracted directory. Use CPython 3.13.

```sh
python3.13 -m venv .venv
.venv/bin/python -m pip --isolated install --no-index --find-links wheelhouse --require-hashes -r requirements.txt
.venv/bin/python -m pip check
cp config/connector.example.json connector/connector.json
cd connector
../.venv/bin/python -m mdp_connectors.DmiVisionV3.calibration_tool --config connector.json --port 8765
```

Set `vision.file` for recorded connector checks. To save calibrations, set
`vision.calibration_setup.source_id` and `vision.calibration_setup.resolution`
to match the actual capture source and native image dimensions. The tool can
inspect uploaded images at different sizes while a calibration setup is absent.
Open `http://127.0.0.1:8765/` and stop with Ctrl+C. Both the connector and
the tool open the same `vision.profile_database` file. Keep that setting
pointing to the same writable, persistent location. Use one environment for
the tool, connector and OCR worker. The installation uses pip. uv is used
for development and resolution.

The connector entry point uses the MDP host's `mdp_link` SDK. The local
Calibration Manager launcher runs with the packaged Python dependencies.

To reproduce the development environment from the extracted source, copy
`lock/uv.lock` to `source/uv.lock` and the derived
`ultralytics-8.4.191+dmi.1-py3-none-any.whl` from the wheelhouse into
`source/.wheels/`. Run `uv sync --project source --locked --extra calibration-tool`
with access to the dependency indexes or a populated uv cache. The installed
pip environment above is available without either.

The shipped wheels are native macOS ARM64 wheels. The lock also targets
CPython 3.13 on Windows x64 and Linux x86-64 glibc. For either target, build
and qualify its native wheelhouse from the V3 repository with
`python -m dmi_computer_vision.scripts.build_v3_single_env <unique-v3_single_venv_run_id>`
before offline installation. On Windows, use the venv interpreter at
`.venv\Scripts\python.exe`. The updated MDP host still needs its own
installer and runtime acceptance on its deployment platform.

## Database and configuration

The monitor registry creates the SQLite database and its version-1 profile
schema on the first saved monitor profile. The calibration store adds its
table on the first saved validation. RC2 databases use the same schema and
can be reused in place. Back up the deployment database using the site's
normal process before replacing a connector package. The archive ships
configuration examples and contains no deployment database or measurements.

To populate a named profile without using the browser, copy and edit
`config/monitor-profile.example.json`, then use
`dmi-v3-register-monitor --database <shared-database-path> <profile-json>`
from the installed Python environment. Display polygons use normalized
image coordinates. The SENSE and TWINS names remain legacy selectors.
The optional legacy SENSE fixed-setup mode requires the site's approved
calibration artifact for its existing rig.

## MDP Main acceptance after the GitLab update

Review the updated MDP repository and example external-tool package before
adding host registration. Confirm:

- Supported Main/SDK versions, package and signing requirements, manifest
  registration, entry command, interpreter and working directory.
- How Main supplies connector settings and a persistent writable path to
  the tool, how it shares the connector environment, and how its installer
  consumes the checked wheelhouse.
- Port allocation, readiness, URL routing or embedding, trusted host and
  browser origin, and the host's authentication, start and stop contract.
- How Main can pass the actual monitor name or ID to the existing Avvia block.

Once the contract is available, add the host-specific registration at the
connector boundary and verify launch, stop, shared database access and
recorded Avvia, Ferma and Verifica in Main. The Calibration Manager workflow uses image uploads.

## Unknown Icon Review

Use the connector environment and configuration to launch the local review tool
from the extracted connector directory.

```sh
../.venv/bin/python -m mdp_connectors.DmiVisionV3.icon_review_tool --config connector.json --port 8766
```

Open `http://127.0.0.1:8766/`. Set `vision.icon_library_directory` to a
writable, persistent folder shared by the connector and tool. The default is
`icon-library` beside the connector configuration. The folder contains
`review.sqlite3` and `dataset/<monitor>/<colour>/<label>.png`. Keep both
together when backing up the library. Existing standalone enrollment
directories remain usable by the runtime. Hand-copied PNGs are outside the
tool's approval index. The MDP Main registration and dynamic Icona picker
require the updated host SDK.
