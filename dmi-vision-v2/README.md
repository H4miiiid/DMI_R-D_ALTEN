# DMI Vision V2

Standalone Python package for one observation of a train DMI screen. The detector,
screen lock, and icon templates come from accepted V2 baseline `1201b74`. This
package owns its camera or replay session and has no GUI or robot-command entry
point.

## Install

Use a virtual environment with Python 3.10 or later and install Tesseract with
English language data. Confirm that `tesseract --list-langs` includes `eng`.

```sh
python -m pip install ./dmi-vision-v2
```

## Capture

```sh
dmi-v2-capture --file /path/to/recording.mp4 --output-dir ./captures
dmi-v2-capture --camera 0 --output-dir ./captures
dmi-v2-capture --bridge http://pi-host:8765/frame.jpg --output-dir ./captures
```

One run uses a five-second detection window from Start. It returns early for a
complete SENSE lock. On timeout or source exhaustion it saves the available
partial result, which can be empty. Source errors appear in the JSON reason.
The supported TWIN detector can provide recognized content on separated displays.
The three-in-five screen lock and experimental mapping apply to connected SENSE.

For experimental millimetres on the matching live Pi/SENSE setup, add
`--calibration /path/to/candidate.json --reference /path/to/DmiPositions.json --origin-epoch setup-id`.
Use the original reference file that matches the calibration fingerprint and an
operator-supplied identifier for the current, fixed setup and robot origin. The
standalone package does not query the robot for its origin. Provide these files
separately from this source directory. A changed camera, mount, DMI position or
origin needs appropriate calibration. A video or local camera can produce pixel
results. Millimetres are experimental and unavailable for incompatible sources,
failed registration or elements outside the existing mapping rules.

## Reading the result

Each file is named `dmi_<capture-id>.json`. The CLI prints the full local path.

- `status` is `complete` or `partial`. `reason` explains how acquisition ended.
- `recognized` describes the last admitted observation. It includes titles,
  field values and icon readings. It is null if no observation was available.
- `confirmed` maps V2 element identities to original frame `pixel` centres,
  corners, activity when observed, and experimental `mm` where available.
  Refer to `alignment_valid`, `missing_required` and `calibration` for context.
  A saved file describes the capture time. Run again to observe a later screen.
- All results carry `observation_only: true`.

The Python API is `dmi_vision_v2.capture.CaptureRunner`. Call
`runner.run(Source("file", path), output_dir)` to get a `CaptureResult` containing
the path and snapshot. Call `runner.cancel()` from another thread to cancel.
A cancelled capture publishes no file. Use Python's usual `if __name__ == "__main__"`
guard for scripts that start a capture.
