# DmiVision V3 for MDP Link

Use the `dmivision-v3.vision` component in Main. The V3 bundle has its own
connector identity and ships the **Avvio Vision V3** and **Verifica Vision V3**
blocks with Italian labels. V2 workflows can continue to select
`dmivision.vision`.

## Configure

1. Install the supplied `dmi-vision-v3` wheel and its dependencies in a Python
   3.13 environment with the host's protocol-v1 `mdp_link` SDK. Automatic block
   registration needs the SDK that accepts `blocks=` and `profiles=` in
   `Connector`. The older protocol-v1 SDK can expose actions, signals and media.
2. Create the separate Paddle environment as described in the runtime README.
   Extract the model archive and copy
   `mdp_connectors/DmiVisionV3/connector.json.example` to `connector.json`.
   Set the MDP address and source. Paths are relative to that file. On Windows,
   the Paddle executable is normally `.venv-paddle/Scripts/python.exe`.
3. Configure a recorded `file` first. The other source kinds are `camera`
   with a numeric `camera` index and optional dimensions, and `bridge` with
   an HTTP(S) `url` ending in `/frame.jpg`. Set `vision.sense_calibration`
   to the appropriate local artifact for SENSE. Keep calibration local.
   Recorded footage with a baked-in HUD can specify `vision.title_exclusions`
   as native-pixel rectangles `[x1, y1, x2, y2]`.
4. Start with `python -m mdp_connectors.DmiVisionV3.connector --config connector.json`
   or the host's normal connector loader. The supplied connector ZIP is unsigned.
   If your loader requires a signature, run the deployment's authorized signer
   on this package before installing it.

## Main blocks

- **Avvia** takes the monitor name or ID. **SENSE** and **TWINS** keep their
  built-in behavior. Vision looks up other names in the local profile registry
  and falls back to pixel-space capture when a profile is unavailable. Wait
  for `motore_pronto` before invoking it. One capture samples up to ten
  frames over five seconds and saves one JSON in `vision.output_dir`.
- **Ferma** cancels the active acquisition. The most recent saved JSON and its
  preview are accessible until another capture is saved or the session ends.
- `risultato_pronto` means the JSON has been saved locally, `blocco` is the
  JSON status, and `file_risultato` names the corresponding file. A successful
  file announcement queues the JSON with the SDK. If announcement raises an
  error, the file can be recovered in `vision.output_dir`.
- **Verifica** uses the latest saved JSON. Text searches normalized titles,
  field values and text buttons. Icon checks match template names, including
  navigation buttons. Scenario checks use the SENSE title or TWINS right title.
  These checks are immediate. `attesa_s` is available for block compatibility.

The bundle is for observation. Host installation, signing, in-application
registration and hardware sources require acceptance on the deployment setup.
