"""Compare offline V3 accuracy and paced performance with the frozen baseline."""

import argparse
from contextlib import closing, nullcontext
import json
import os
from pathlib import Path
import platform
import re
import sys
from time import monotonic

import cv2
import numpy as np

from dmi_computer_vision.scripts.v3_i3_replay import (
    LOCK, LOCK_SHA256, QUALIFICATION, RUNS, SELECTION, SELECTION_SHA256,
    check_environment, summarize_result,
)
from dmi_computer_vision.src.dmi.v3.adapters import V3_CHECKPOINT, V3_CHECKPOINT_SHA256, load_v3_detector
from dmi_computer_vision.src.dmi.v3.capture import CaptureAnalyzer, CaptureRunner
from dmi_computer_vision.src.dmi.v3.inventory import sha256
from dmi_computer_vision.src.dmi.v3.paddle_worker import PaddleCropWorker
from dmi_computer_vision.src.dmi.v3.projection import DEFAULT_SENSE_CALIBRATION
from dmi_computer_vision.src.dmi.v3.recognition import CropRecognizer, IconMatcher
from dmi_computer_vision.src.dmi.v3.sources import RecordedFrames

REFERENCE = RUNS / "v3_unfamiliar_2026-12-02_six_clip_final/summary.json"
SENSE_SHA256 = "44130453ebe905a46a8d31efbf23ee4fc5f105e2d8882a2ec5b8abc0670667b2"


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def save(path, data):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, indent=2, allow_nan=False)
        stream.write("\n")


def compare(snapshot, accepted, matrix):
    actual, expected = snapshot["elements"], accepted["elements"]
    if (len(actual) != len(expected) or snapshot["calibration"] != accepted["calibration"]
            or snapshot["status"] != accepted["status"] or not snapshot["observation_only"]):
        raise ValueError(f"Unexpected snapshot coverage, status or calibration: {snapshot['source']['path']}")
    maximum_px = 0.0
    for row, prior in zip(actual, expected, strict=True):
        for key in ("class", "display_id", "name", "values", "geometry_confirmed"):
            if row[key] != prior[key]:
                raise ValueError(f"Changed {key}: {prior!r} -> {row!r}")
        maximum_px = max(maximum_px, *(abs(a - b) for a, b in zip(row["box_px"], prior["box_px"], strict=True)))
        if row["class"] in {"box", "title"}:
            if {"centre_px", "centre_mm"}.intersection(row):
                raise ValueError("A box or title exported a centre")
            continue
        x, y = row["centre_px"]
        maximum_px = max(maximum_px, abs(x - prior["centre_px"][0]), abs(y - prior["centre_px"][1]))
        mm = None
        if snapshot["monitor_type"] == "SENSE":
            u, v, scale = matrix @ [x, y, 1]
            mm = [round(u / scale, 1), round(v / scale, 1)]
        if row["centre_mm"] != mm:
            raise ValueError(f"Incorrect projection of {row['centre_px']}: {row['centre_mm']} vs {mm}")
    if maximum_px > 2:
        raise ValueError(f"Recorded geometry shifted by up to {maximum_px:.3f} px")
    return maximum_px


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id")
    parser.add_argument("--qualified", action="store_true", help="Use and verify the split-environment baseline")
    parser.add_argument("--paced-repeats", type=int, default=0, help="Timed runs per recording after the accuracy check")
    args = parser.parse_args()
    if not re.fullmatch(r"v3_single_venv_[A-Za-z0-9_-]+", args.run_id) or args.paced_repeats < 0:
        parser.error("Use a unique v3_single_venv_ run ID and a nonnegative repeat count")
    out = RUNS / args.run_id
    calibration = DEFAULT_SENSE_CALIBRATION
    for path, digest in [(V3_CHECKPOINT, V3_CHECKPOINT_SHA256), (SELECTION, SELECTION_SHA256),
                         (calibration, SENSE_SHA256)]:
        if sha256(path) != digest:
            raise ValueError(f"Frozen input hash mismatch: {path}")
    specs = load(SELECTION)["sources"]
    accepted = {row["source"]: row for row in load(REFERENCE)["captures"]}
    for spec in specs:
        prior = accepted[spec["path"]]
        if sha256(Path(spec["path"])) != spec["sha256"] or sha256(Path(prior["path"])) != prior["sha256"]:
            raise ValueError(f"Frozen recording or snapshot hash mismatch: {spec['path']}")
    matrix = np.asarray(load(calibration)["models"]["homography"]["matrix"])
    qualification = load(QUALIFICATION)
    models = Path(qualification["ocr"]["PP-OCRv6 Tiny"]["local_path"])
    python = Path(sys.executable)
    if args.qualified:
        paddle = qualification["environments"]["paddle_ocr_standalone"]
        check_environment(python, LOCK, LOCK_SHA256)
        python = Path(paddle["python"])
        check_environment(python, Path(paddle["requirements"]), paddle["sha256"])

    out.mkdir(exist_ok=False)
    (out / "cache").mkdir()
    os.environ.update({
        "OMP_THREAD_LIMIT": "1", "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1",
        "YOLO_CONFIG_DIR": str((out / "ultralytics").absolute()),
        "PADDLE_PDX_CACHE_HOME": str((out / "paddle-cache").absolute()),
        "MPLCONFIGDIR": str((out / "matplotlib").absolute()),
        "XDG_CACHE_HOME": str((out / "cache").absolute()),
    })
    cv2.setNumThreads(1)
    report = {"platform": platform.platform(), "runtime_python": sys.executable, "worker_python": str(python),
              "checkpoint_sha256": V3_CHECKPOINT_SHA256, "opencv": cv2.__version__, "numpy": np.__version__,
              "accuracy": [], "paced": [], "worker_startup_ms": []}
    runner = CaptureRunner(sense_calibration_path=calibration)
    worker = None
    try:
        started = monotonic()
        with closing(load_v3_detector()) as detector:
            detector.detect_frame(np.zeros((480, 640, 3), dtype=np.uint8))
            report["detector_startup_ms"] = (monotonic() - started) * 1000
            settings = {**detector.options, "threads": 1, "opencv_threads": cv2.getNumThreads()}
            report["detector_settings"] = settings
            templates = IconMatcher()
            for repeat in range(args.paced_repeats + 1):
                for spec in specs:
                    if worker is None or worker.process.poll() is not None:
                        if worker is not None:
                            worker.close()
                        started = monotonic()
                        worker = PaddleCropWorker(python, models)
                        worker.read_crops([np.full((48, 96), 255, dtype=np.uint8)], multiline=[False])
                        report["worker_startup_ms"].append((monotonic() - started) * 1000)
                    monitor = spec["group"].upper()
                    analyzer = CaptureAnalyzer(detector, CropRecognizer(worker, templates), monitor,
                                               exclusions=tuple(map(tuple, spec["scoring_exclusions_xyxy"])))
                    result = runner.run(lambda: closing(RecordedFrames(spec["path"], expected=spec)),
                                        lambda: nullcontext(analyzer), out, monitor=monitor,
                                        source_metadata={"path": spec["path"]}, detector_metadata=settings,
                                        seed=13, paced=bool(repeat))
                    row = summarize_result(result)
                    row["unfamiliar_icons"] = len(result.diagnostics["unfamiliar_icons"])
                    if not result.worker_released and not runner.wait_idle(1):
                        raise RuntimeError("Capture worker did not release its source")
                    errors = []
                    if not repeat:
                        prior = accepted[spec["path"]]
                        if row["frame_ids"] != prior["frame_ids"]:
                            errors.append("Recorded frame IDs changed")
                        if row["recognized"] != prior["recognized"]:
                            errors.append(f"{row['recognized']} of {prior['recognized']} expected OCR frames completed")
                        if row["unfamiliar_icons"]:
                            errors.append("Unexpected unfamiliar icon")
                        try:
                            row["max_geometry_delta_px"] = compare(result.snapshot, load(prior["path"]), matrix)
                        except ValueError as error:
                            errors.append(str(error))
                    row["accuracy_errors"] = errors
                    timings = [slot["timing_ms"] for slot in result.diagnostics["slots"] if "timing_ms" in slot]
                    row["per_frame_timing_ms"] = timings
                    report["paced" if repeat else "accuracy"].append(row)
                    print(repeat, row["source"], row["recognized"], round(result.wall_ms), flush=True)
    finally:
        try:
            if worker is not None:
                worker.close()
        finally:
            save(out / "report.json", report)
    if any(row["accuracy_errors"] for row in report["accuracy"]):
        raise SystemExit(f"Recorded regression checks failed. See {out / 'report.json'}.")


if __name__ == "__main__":
    main()
