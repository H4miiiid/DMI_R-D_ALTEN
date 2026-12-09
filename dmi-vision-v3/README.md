# DMI Vision V3 runtime

DMI Vision V3 captures one observation-only snapshot from the configured DMI
source. The Main application uses the companion `dmivision-v3` connector.

Install the wheel in a Python 3.13 detector environment together with its declared
dependencies. Use a second Python 3.13 environment for PaddleOCR, install
`requirements-paddle.txt` there and install the same wheel there with
`pip install --no-deps ...`. The two environments use different pinned NumPy
versions. Point `ocr_python` at the second environment's Python executable.
The model archive supplies the pinned YOLO26n checkpoint and PP-OCRv6 Tiny
recognition files. The runtime verifies both model hashes before inference.

For a recorded check without MDP Link:

```sh
dmi-v3-capture --file recording.mp4 --monitor TWINS --output-dir captures \
  --detector models/best_yolo26n.pt --ocr-python .venv-paddle/bin/python \
  --ocr-models models/paddle
```

With a matching configured SENSE setup, supply `--sense-calibration` with its
saved homography artifact. SENSE millimetres are rounded to one decimal place.
TWINS results contain whole-pixel centres and null millimetres. Each result
contains one row per observed object. `partial` reports unknown screen coverage.

The public API is `dmi_vision_v3.VisionRuntime` with `RuntimeConfig` and
`Source`. Call `prepare()` before invoking `run()`, and call `close()` when
the consumer ends its session. `run()` returns an atomically saved JSON path,
the snapshot and an optional annotated JPEG. The runtime reuses prepared models
and acquires one source per capture.
