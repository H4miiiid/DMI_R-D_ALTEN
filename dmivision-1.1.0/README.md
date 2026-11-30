# DmiVision 1.1.0

MDP Link connector for the standalone DMI Vision V2 package. It retains the
`dmivision.vision` component, workflow blocks, Italian UI, and icon thumbnails.

## Setup

1. Install `dmi-vision-v2` in the Python environment used by MDP Link. Install
   Tesseract with English language data and use the host-provided `mdp_link` SDK.
2. Copy `mdp_connectors/DmiVision/connector.json.example` to `connector.json`
   and set the MDP address and vision source.
3. From this directory, run
   `python -m mdp_connectors.DmiVision.connector --config connector.json`.
   Use the host's normal connector loader if it manages the process.

Set `vision.source` to `camera` with an index and optional width/height, `file`
with a `file` path, or `bridge` with a `url` ending in `/frame.jpg`. Set
`vision.output_dir` to select the local result location (default `captures`).
Relative paths are resolved from `connector.json`.

For the matching live SENSE setup, set `vision.mapping` with `calibration`,
`reference` and `origin_epoch` as described in the V2 package. Without a
compatible mapping, the JSON still contains pixel coordinates.

## Workflow

- **Avvia** starts one capture. At complete lock or the five-second deadline,
  it saves the available result and attempts to announce the JSON as a file.
  **Ferma** requests cancellation of an active capture. It leaves a previously
  completed capture accessible. Use **Avvia** again to read a later screen.
- `risultato_pronto` means a JSON file has been saved, even for an empty partial
  result. `valido` means the saved result contains a recognized observation,
  and says nothing about current screen freshness. `blocco` reports `complete`
  or `partial`. `file_risultato` gives the JSON filename. The preview is the
  last saved annotated image and is blank while a new capture is in progress.
- **Verifica** checks the saved text, left-side icon, or right-side page. The
  existing `attesa_s` input is retained for workflow compatibility. Checks are
  immediate because the saved data cannot change. With no saved file, checks
  return `NO_RESULT`. Text checks use the existing substring match.
- If file announcement fails, the JSON remains in `output_dir` and the connector
  reports a warning. The filename is a local handoff key as well as the announced
  filename. Full coordinates and field values are in the JSON.

The old signature was left with version 1.0.0. Version 1.1.0 needs a new signature
from the deployment's package signer if the host enforces signing. Before host
validation, obtain the OS and Python version, the installed `mdp_link` SDK version,
and the connector install/signing procedure. On a test host, run **Avvia**, open
the announced JSON, and exercise a text, icon, and scenario check.
