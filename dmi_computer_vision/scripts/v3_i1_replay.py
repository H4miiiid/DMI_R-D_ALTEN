"""Replay V3-I1 on the frozen SENSE and TWINS sources from the repository root."""

import argparse
from collections import Counter
from dataclasses import asdict
from hashlib import sha256 as digest_bytes
import json
import math
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
from time import perf_counter

import cv2
import numpy as np

from dmi_computer_vision.src.dmi.shared.output.json_writer import write_record
from dmi_computer_vision.src.dmi.v3.adapters import V3_CHECKPOINT, V3_CHECKPOINT_SHA256, load_v3_detector
from dmi_computer_vision.src.dmi.v3.encoding import AnnotatedVideo
from dmi_computer_vision.src.dmi.v3.inventory import sha256, video_properties
from dmi_computer_vision.src.dmi.v3.observations import (
    SENSE_SCOPE_EDGE, SENSE_SCOPE_RETRY_EDGE, TITLE_DISPLAY_COVERAGE, TWINS_SCOPE_EDGE,
    display_scopes, select_titles,
)

RUNS = Path("runs/V3")
PREFLIGHT = RUNS / "preflight"
SELECTION = PREFLIGHT / "driver_level_main.json"
SELECTION_SHA256 = "bb9c03c30aaa69e73daefc134b2a0e070ea5eff0896c0b9b7b21060704620e82"
LOCK = PREFLIGHT / "requirements.lock.txt"
LOCK_SHA256 = "b4b647753f0794442d758a850bbc02b74d48a2b3f6057d7297aabf627e13f30b"
CONTROL_COLORS = {"box": (210, 95, 230), "button": (25, 205, 255), "input field": (255, 245, 50)}


def annotate(frame, record, *, show_controls=True):
    """Draw native predictions on a copy of the original frame."""
    image = frame.copy()
    for scope in record["display_scopes"]:
        points = np.rint(scope["polygon"]).astype(np.int32)
        cv2.polylines(image, [points], True, (255, 180, 30), 2, cv2.LINE_AA)
    if show_controls:
        for prediction in record["predictions"]:
            color = CONTROL_COLORS.get(prediction["class"])
            if color is None:
                continue
            x1, y1, x2, y2 = map(round, prediction["box_px"])
            cv2.rectangle(image, (x1, y1), (x2, y2), color, 2)
            centre = prediction.get("centre_px")
            if centre is not None:
                cv2.circle(image, tuple(centre), 4, color, -1)
        right = image.shape[1] - 12
        for label, color in reversed(CONTROL_COLORS.items()):
            font = cv2.FONT_HERSHEY_SIMPLEX
            (width, _), _ = cv2.getTextSize(label, font, 0.72, 2)
            left = right - width - 36
            if left < 0:
                break
            cv2.rectangle(image, (left, 9), (right, 44), (15, 15, 15), -1)
            cv2.rectangle(image, (left + 8, 19), (left + 21, 32), color, 2)
            cv2.putText(image, label, (left + 27, 34), font, 0.72, (245, 245, 245), 2, cv2.LINE_AA)
            right = left - 4
    for decision in record["title_decisions"]:
        prediction = record["predictions"][decision["prediction_index"]]
        x1, y1, x2, y2 = map(round, prediction["box_px"])
        selected = decision["status"] == "selected"
        color = (90, 255, 70) if selected else (45, 110, 255)
        cv2.rectangle(image, (x1, y1), (x2, y2), color, 3)
        label = (f"{decision['display_id']} {prediction['confidence']:.2f}"
                 if selected else decision["status"])
        cv2.putText(image, label, (x1, max(24, y1 - 8)), cv2.FONT_HERSHEY_SIMPLEX,
                    0.78, color, 2, cv2.LINE_AA)
    return image


def verify_video(path, rows, size):
    capture = cv2.VideoCapture(str(path), cv2.CAP_FFMPEG)
    try:
        if not capture.isOpened() or video_properties(capture)[:2] != size:
            raise ValueError(f"Invalid annotated output size: {path}")
        error = 0.0
        count = 0
        with rows.open() as stream:
            for line in stream:
                row = json.loads(line)
                if not capture.grab():
                    raise ValueError(f"Annotated video ended before frame {count}: {path}")
                timestamp = capture.get(cv2.CAP_PROP_POS_MSEC) / 1000
                error = max(error, abs(timestamp - row["video_time"]))
                count += 1
        if capture.grab() or error > 0.000002:
            raise ValueError(f"Annotated output frames or timestamps differ: {path}")
        return {"frames": count, "max_pts_error_seconds": error}
    finally:
        capture.release()


def replay_source(spec, detector, destination):
    path = Path(spec["path"])
    if sha256(path) != spec["sha256"]:
        raise ValueError(f"Source changed since the frozen selection: {path}")
    capture = cv2.VideoCapture(str(path), cv2.CAP_FFMPEG)
    writer = None
    started = perf_counter()
    timings = []
    predictions = Counter()
    frames_by_class = Counter()
    decisions = Counter()
    selected_by_display = Counter()
    geometry_paths = Counter()
    missing_scope_frames = 0
    no_selected_title_frames = 0
    try:
        if not capture.isOpened():
            raise ValueError(f"Could not open {path}")
        width, height, _, fps = video_properties(capture)
        if (width, height, fps) != (spec["width"], spec["height"], spec["native_fps"]):
            raise ValueError(f"Source video properties changed: {path}")
        monitor = spec["group"].upper()
        exclusions = tuple(map(tuple, spec["scoring_exclusions_xyxy"]))
        name = f"{path.parent.name}_{path.stem}" if monitor == "SENSE" else path.stem
        directory = destination / spec["group"] / name
        directory.mkdir(parents=True, exist_ok=False)
        video = directory / "annotated.mp4"
        rows = directory / "frames.jsonl"
        writer = AnnotatedVideo(video, (width, height), fps)
        previous_time = -1.0
        with rows.open("x") as stream:
            for index in range(spec["decoded_frames"]):
                ok, frame = capture.read()
                if not ok or frame.shape[:2] != (height, width):
                    raise ValueError(f"Frame missing or dimensions changed at {path} #{index}")
                timestamp = capture.get(cv2.CAP_PROP_POS_MSEC) / 1000 - spec["first_presentation_seconds"]
                if not math.isfinite(timestamp) or timestamp < 0 or timestamp <= previous_time:
                    raise ValueError(f"Invalid presentation time at {path} #{index}")
                previous_time = timestamp

                tick = perf_counter()
                detection = detector.detect_frame(frame)
                detected = perf_counter()
                scopes, diagnostics = display_scopes(frame, monitor)
                scoped = perf_counter()
                selection = select_titles(detection.predictions, scopes, exclusions=exclusions)
                selected = perf_counter()
                ms = 1000 * np.diff([tick, detected, scoped, selected])

                classes = Counter(item.native_class for item in detection.predictions)
                predictions.update(classes)
                frames_by_class.update(classes.keys())
                decisions.update(decision.status for decision in selection.decisions)
                selected_scopes = [decision.display_id for decision in selection.decisions
                                   if decision.status == "selected"]
                selected_by_display.update(selected_scopes)
                geometry_paths[diagnostics.get("path", "unavailable")] += 1
                missing_scope_frames += not scopes
                no_selected_title_frames += not selected_scopes

                raw = []
                for item in detection.predictions:
                    row = {"class": item.native_class, "box_px": item.box,
                           "confidence": item.detection_confidence}
                    centre = item.centre_px
                    if centre is not None:
                        row["centre_px"] = [round(coordinate) for coordinate in centre]
                    raw.append(row)
                transform = detection.transform
                record = {
                    "frame": index, "video_time": timestamp,
                    "letterbox": {**asdict(transform), "input_size": detector.image_size,
                                  "resized_size": [round(width * transform.scale_x),
                                                   round(height * transform.scale_y)]},
                    "display_scopes": [asdict(scope) for scope in scopes],
                    "display_geometry": diagnostics, "predictions": raw,
                    "title_decisions": [asdict(decision) for decision in selection.decisions],
                }
                preview_started = perf_counter()
                image = annotate(frame, record)
                preview_drawn = perf_counter()
                writer.write(image, timestamp)
                submitted = perf_counter()
                timings.append([*ms, ms.sum(), 1000 * (preview_drawn - preview_started),
                                1000 * (submitted - preview_drawn)])
                record["timing_ms"] = dict(zip(TIMING_STAGES, timings[-1], strict=True))
                write_record(stream, record)
            if capture.grab():
                raise ValueError(f"Source has more frames than the frozen selection: {path}")
    finally:
        capture.release()
        if writer is not None:
            writer.close()

    return {
        "path": str(path), "sha256": spec["sha256"], "monitor": monitor,
        "frame_size": [width, height], "frames": len(timings), "native_fps": fps,
        "overlay_exclusions_xyxy": exclusions, "geometry_paths": geometry_paths,
        "predictions_by_class": predictions, "frames_by_class": frames_by_class,
        "title_decisions": decisions, "selected_by_display": selected_by_display,
        "missing_scope_frames": missing_scope_frames,
        "no_selected_title_frames": no_selected_title_frames,
        "timing_ms": summarize(timings), "replay_seconds": perf_counter() - started,
        "annotated_video": str(video), "per_frame_jsonl": str(rows),
        "verified_video": verify_video(video, rows, (width, height)),
    }, timings


TIMING_STAGES = ("detector", "display_geometry", "title_selection", "total_analysis",
                 "preview_drawing", "preview_encode_submit")


def summarize(timings):
    return {name: {"mean": float(np.mean(values)), "p95": float(np.percentile(values, 95))}
            for name, values in zip(TIMING_STAGES, np.asarray(timings).T, strict=True)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id", help="Unique output directory name under runs/V3")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", args.run_id):
        parser.error("Use an alphanumeric run ID with optional underscores or hyphens")
    cache = Path("outputs/v3_preflight")
    os.environ.update({"YOLO_CONFIG_DIR": str((cache / "ultralytics").resolve()),
                       "MPLCONFIGDIR": str((cache / "matplotlib").resolve()),
                       "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1"})

    installed = subprocess.check_output([sys.executable, "-m", "pip", "--disable-pip-version-check", "freeze", "--all"])
    if sha256(LOCK) != LOCK_SHA256 or digest_bytes(installed).hexdigest() != LOCK_SHA256:
        parser.error("Python dependencies differ from the frozen preflight environment")
    if sha256(SELECTION) != SELECTION_SHA256:
        parser.error("Source selection differs from the frozen preflight selection")
    import av
    import torch
    import ultralytics

    sources = json.loads(SELECTION.read_text())["sources"]
    cv2.setNumThreads(1)
    destination = RUNS / args.run_id
    destination.mkdir(exist_ok=False)
    implementation = Path("dmi_computer_vision/src/dmi/v3")
    code = [Path(__file__).relative_to(Path.cwd()), implementation / "adapters.py",
            implementation / "observations.py", implementation / "encoding.py",
            implementation.parent / "shared/detection/display_geometry.py"]
    summary = {"status": "running", "observation_only": True, "sources": [],
               "selection": str(SELECTION), "selection_sha256": SELECTION_SHA256,
               "dependency_lock_sha256": LOCK_SHA256, "code_sha256": {str(path): sha256(path) for path in code},
               "title_minimum_display_coverage": TITLE_DISPLAY_COVERAGE,
               "display_measurement_max_edge": {"SENSE": SENSE_SCOPE_EDGE, "TWINS": TWINS_SCOPE_EDGE},
               "display_retry_max_edge": {"SENSE": SENSE_SCOPE_RETRY_EDGE, "TWINS": "native"},
               "exported_centre_px": "nearest whole native pixel",
               "weights": str(V3_CHECKPOINT), "weights_sha256": V3_CHECKPOINT_SHA256,
               "versions": {"platform": platform.platform(), "python": platform.python_version(),
                            "opencv": cv2.__version__, "torch": torch.__version__,
                            "ultralytics": ultralytics.__version__, "av": av.__version__}}
    started = perf_counter()
    detector = None
    try:
        detector = load_v3_detector()
        loaded = perf_counter()
        detector.detect_frame(np.zeros((1728, 2304, 3), dtype=np.uint8))
        warmed = perf_counter()
        backend = detector.model.predictor.model
        if backend.end2end or backend.fp16 or backend.device.type != "cpu" or torch.get_num_threads() != 1:
            raise RuntimeError("Detector backend differs from the accepted replay settings")
        summary.update(settings={**detector.options, "threads": torch.get_num_threads(),
                                 "end_to_end_head": backend.end2end,
                                 "opencv_threads": cv2.getNumThreads()},
                       classes=detector.classes, model_load_seconds=loaded - started,
                       first_inference_seconds=warmed - loaded)
        all_timings = []
        for spec in sources:
            result, timings = replay_source(spec, detector, destination)
            summary["sources"].append(result)
            all_timings.extend(timings)
            print(f"{result['monitor']} {result['path']}: {result['frames']} frames", flush=True)
        summary.update(status="complete", timing_ms=summarize(all_timings))
    except BaseException as error:
        summary.update(status="failed", failure=f"{type(error).__name__}: {error}")
        raise
    finally:
        if detector is not None:
            detector.close()
        summary["runtime_seconds"] = perf_counter() - started
        with (destination / "summary.json").open("x") as stream:
            json.dump(summary, stream, indent=2, allow_nan=False)
            stream.write("\n")


if __name__ == "__main__":
    main()
