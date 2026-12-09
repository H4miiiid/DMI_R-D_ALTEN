"""Run V3-I3 captures against the frozen recordings from the repository root."""

import argparse
from contextlib import closing, nullcontext
import json
import os
from pathlib import Path
import subprocess
import sys
from time import monotonic

import cv2
import numpy as np

from dmi_computer_vision.scripts.v3_i1_replay import RUNS, SELECTION, SELECTION_SHA256, LOCK, LOCK_SHA256
from dmi_computer_vision.scripts.v3_i2_replay import QUALIFICATION, timing_summary
from dmi_computer_vision.src.dmi.v3.adapters import V3_CHECKPOINT, V3_CHECKPOINT_SHA256, load_v3_detector
from dmi_computer_vision.src.dmi.v3.capture import CaptureAnalyzer, CaptureRunner
from dmi_computer_vision.src.dmi.v3.inventory import sha256
from dmi_computer_vision.src.dmi.v3.paddle_worker import CROP_BATCH_SIZE, CROP_MODEL, CROP_MODEL_SHA256, PaddleCropWorker
from dmi_computer_vision.src.dmi.v3.projection import DEFAULT_SENSE_CALIBRATION
from dmi_computer_vision.src.dmi.v3.recognition import CropRecognizer, IconMatcher

from dmi_computer_vision.src.dmi.v3.sources import RecordedFrames


def check_environment(python, lock, expected):
    installed = subprocess.check_output([str(python), "-m", "pip", "--disable-pip-version-check", "--no-cache-dir",
                                         "freeze", "--all"])
    if sha256(lock) != expected or installed != lock.read_bytes():
        raise ValueError(f"Installed dependencies do not match {lock}")


def summarize_result(result):
    snapshot = result.snapshot
    sampling = snapshot["sampling"]
    slots = result.diagnostics["slots"]
    phases = {}
    for slot in slots:
        for name, duration in slot.get("timing_ms", {}).items():
            phases.setdefault(name, []).append(duration)
    timings = {name: timing_summary([{name: value} for value in values])[name]
               for name, values in phases.items()}
    return {
        "path": str(result.path), "sha256": sha256(result.path), "source": snapshot["source"]["path"],
        "snapshot_bytes": result.path.stat().st_size, "element_count": len(snapshot["elements"]),
        "calibration": snapshot["calibration"],
        "clock_basis": sampling["clock_basis"], "status": snapshot["status"], "reason": snapshot["reason"],
        "failure": snapshot["failure"], "acquired": sampling["acquired_count"],
        "detected": sampling["detected_count"], "recognized": sampling["recognized_count"],
        "missed_intervals": sampling["missed_intervals"], "unrecognized": sampling["acquired_count"] - sampling["recognized_count"],
        "capture_end_seconds": sampling["end_offset_seconds"],
        "time_to_first_observation_ms": sampling["time_to_first_observation_ms"],
        "frame_ids": [slot["frame_id"] for slot in slots if "frame_id" in slot],
        "source_seconds": [slot["source_seconds"] for slot in slots if "source_seconds" in slot],
        "confirmed_geometry": snapshot["coverage"]["geometry_confirmed_by_class"],
        "timing_ms": {**timings, "cleanup": result.cleanup_ms, "reduction": result.reduction_ms,
                      "serialization": result.serialization_ms,
                      "wall_to_saved": result.wall_ms}, "worker_released": result.worker_released,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id")
    parser.add_argument("--seed", type=int, default=13)
    parser.add_argument("--sense-calibration", type=Path, default=DEFAULT_SENSE_CALIBRATION,
                        help="Saved SENSE homography artifact to use for direct projection")
    parser.add_argument("--paced", action="store_true", help="Pace recording frames by presentation time on the wall clock")
    parser.add_argument("--source", type=int, action="append", choices=range(6),
                        help="Zero-based frozen-selection index. Repeat to select more than one recording")
    args = parser.parse_args()
    if not args.run_id or not args.run_id.replace("_", "").replace("-", "").isalnum():
        parser.error("Use an alphanumeric run ID with optional hyphens or underscores")
    os.environ.update({"OMP_THREAD_LIMIT": "1", "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1",
                       "YOLO_CONFIG_DIR": str(Path("outputs/v3_preflight/ultralytics").resolve()),
                       "PADDLE_PDX_CACHE_HOME": str(Path("outputs/v3_preflight/paddle_cache").resolve())})
    cv2.setNumThreads(8)
    if sha256(V3_CHECKPOINT) != V3_CHECKPOINT_SHA256 or sha256(SELECTION) != SELECTION_SHA256:
        parser.error("Detector checkpoint or recording selection hash does not match the accepted evidence")
    selection = json.loads(SELECTION.read_text())["sources"]
    specs = [selection[index] for index in args.source] if args.source else selection
    for spec in specs:
        if not spec["presentation_timestamps_valid"] or sha256(Path(spec["path"])) != spec["sha256"]:
            parser.error(f"Recording or timestamps differ from the frozen selection: {spec['path']}")
    qualification = json.loads(QUALIFICATION.read_text())
    environment = qualification["environments"]["paddle_ocr_standalone"]
    executable = Path(environment["python"])
    check_environment(Path(sys.executable), LOCK, LOCK_SHA256)
    check_environment(executable, Path(environment["requirements"]), environment["sha256"])
    engine = qualification["ocr"]["PP-OCRv6 Tiny"]
    model_root = Path(engine["local_path"])
    destination = RUNS / args.run_id
    destination.mkdir(exist_ok=False)
    diagnostics_dir = destination / "diagnostics"
    diagnostics_dir.mkdir()
    summary = {"status": "running", "observation_only": True, "selection_sha256": SELECTION_SHA256,
               "detector_lock_sha256": LOCK_SHA256, "ocr_lock_sha256": environment["sha256"],
               "ocr": {"model": CROP_MODEL, "file_sha256": CROP_MODEL_SHA256,
                       "device": "cpu", "threads": 1, "precision": "fp32", "batch_size": CROP_BATCH_SIZE},
               "seed": args.seed, "captures": []}
    runner = CaptureRunner(sense_calibration_path=args.sense_calibration)
    detector = recognizer = None
    try:
        started = monotonic()
        detector = load_v3_detector()
        summary["detector_load_ms"] = (monotonic() - started) * 1000
        started = monotonic()
        detector.detect_frame(np.zeros((specs[0]["height"], specs[0]["width"], 3), dtype=np.uint8))
        summary["detector_warmup_ms"] = (monotonic() - started) * 1000
        summary["detector"] = {"name": "YOLO26n", "weights": str(V3_CHECKPOINT), "sha256": V3_CHECKPOINT_SHA256,
                               "settings": {**detector.options, "threads": 1, "opencv_threads": cv2.getNumThreads()}}
        templates = IconMatcher()
        summary["ocr_startup_ms"] = []
        for spec in specs:
            if recognizer is None or recognizer.ocr.process.poll() is not None:
                started = monotonic()
                ocr = PaddleCropWorker(executable, model_root)
                recognizer = CropRecognizer(ocr, templates)
                ocr.read_crops([np.full((48, 96), 255, dtype=np.uint8)], multiline=[False])
                summary["ocr_startup_ms"].append((monotonic() - started) * 1000)
            monitor = spec["group"].upper()
            analyzer = CaptureAnalyzer(detector, recognizer, monitor,
                                       exclusions=tuple(map(tuple, spec["scoring_exclusions_xyxy"])))
            metadata = {"kind": "recorded_replay", "path": spec["path"], "sha256": spec["sha256"],
                        "frame_size": [spec["width"], spec["height"]], "native_fps": spec["native_fps"],
                        "timestamp_basis": "video_presentation_time", "paced": args.paced}
            result = runner.run(lambda: closing(RecordedFrames(spec["path"], expected=spec)), lambda: nullcontext(analyzer), destination,
                                monitor=monitor, source_metadata=metadata, detector_metadata=summary["detector"],
                                seed=args.seed, paced=args.paced)
            row = summarize_result(result)
            diagnostic_path = diagnostics_dir / result.path.name
            with diagnostic_path.open("x", encoding="utf-8") as stream:
                json.dump(result.diagnostics, stream, indent=2, allow_nan=False, ensure_ascii=False)
                stream.write("\n")
            row["diagnostics"] = str(diagnostic_path)
            summary["captures"].append(row)
            print(f"{row['source']} {row['acquired']}/{row['recognized']} acquired/recognized, "
                  f"{row['reason']}, {row['timing_ms']['wall_to_saved']:.0f} ms to file", flush=True)
            if not result.worker_released and not runner.wait_idle(1.0):
                raise RuntimeError("The previous source or native inference is still releasing its resources")
        summary["status"] = "complete"
    except BaseException as error:
        summary.update(status="failed", failure=f"{type(error).__name__}: {error}")
        raise
    finally:
        if runner.wait_idle(1.0):
            if recognizer is not None:
                recognizer.close()
            if detector is not None:
                detector.close()
        with (destination / "summary.json").open("x") as stream:
            json.dump(summary, stream, indent=2, allow_nan=False)
            stream.write("\n")


if __name__ == "__main__":
    main()
