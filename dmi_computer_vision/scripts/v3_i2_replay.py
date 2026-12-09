"""Replay V3 crop recognition over frozen detector evidence and recorded pixels."""

import argparse
from collections import Counter
from contextlib import ExitStack
from dataclasses import asdict
import json
import os
from pathlib import Path
import subprocess
from time import perf_counter

import cv2
import numpy as np

from dmi_computer_vision.scripts.v3_i1_replay import RUNS, annotate, verify_video
from dmi_computer_vision.src.dmi.shared.output.json_writer import write_record
from dmi_computer_vision.src.dmi.v3.adapters import V3_CHECKPOINT, V3_CHECKPOINT_SHA256
from dmi_computer_vision.src.dmi.v3.encoding import AnnotatedVideo
from dmi_computer_vision.src.dmi.v3.inventory import sha256
from dmi_computer_vision.src.dmi.v3.observations import DisplayScope, Element, display_scopes, select_titles
from dmi_computer_vision.src.dmi.v3.paddle_worker import CROP_BATCH_SIZE, CROP_MODEL, CROP_MODEL_SHA256, PaddleCropWorker
from dmi_computer_vision.src.dmi.v3.preview import draw_labels, place_labels
from dmi_computer_vision.src.dmi.v3.recognition import (
    CropRecognizer, IconMatcher, ICON_MARGIN, ICON_MINIMUM, TEXT_MINIMUM, TRIANGLE_ARROW_MINIMUM,
)

ACCEPTED = RUNS / "v3_i1_2026-11-30_optimized/summary.json"
TRAIN = RUNS / "yolo26n_ft/train_data/summary.json"
QUALIFICATION = RUNS / "preflight/qualification.json"


def load_accepted(path):
    summary = json.loads(path.read_text())
    if (summary["status"] != "complete" or summary["weights_sha256"] != V3_CHECKPOINT_SHA256
            or sha256(Path(summary["selection"])) != summary["selection_sha256"]):
        raise ValueError(f"Unexpected frozen detector run: {path}")
    return summary


def sample_record(frame, archived):
    predictions = [{"class": item["native_class"], "box_px": item["box"],
                    "confidence": item["detection_confidence"]} for item in archived["detections"]]
    for prediction in predictions:
        if prediction["class"] in {"button", "input field"}:
            x1, y1, x2, y2 = prediction["box_px"]
            prediction["centre_px"] = [round((x1 + x2) / 2), round((y1 + y2) / 2)]
    elements = [observation(row) for row in predictions]
    scopes, geometry = display_scopes(frame, "TWINS")
    selection = select_titles(elements, scopes)
    return {"frame": archived["frame"], "video_time": archived["video_time"],
            "display_scopes": [asdict(scope) for scope in scopes], "display_geometry": geometry,
            "predictions": predictions, "title_decisions": [asdict(item) for item in selection.decisions]}


def observation(row, display=None):
    return Element(tuple(row["box_px"]), row["class"], row["class"], row["confidence"], display_id=display)


def recognize_record(recognizer, frame, record):
    selected = {d["prediction_index"]: d["display_id"] for d in record["title_decisions"]
                if d["status"] == "selected"}
    indices = [i for i, row in enumerate(record["predictions"]) if row["class"] != "title" or i in selected]
    scopes = [DisplayScope(scope["display_id"], tuple(map(tuple, scope["polygon"])))
              for scope in record["display_scopes"]]
    result = recognizer.recognize(frame, [observation(record["predictions"][i], selected.get(i)) for i in indices],
                                  scopes=scopes)
    readings = []
    for index, reading in zip(indices, result.readings, strict=True):
        item = asdict(reading)
        item.pop("element")
        readings.append({"prediction_index": index, **item})
    timing = {"prepare": result.prepare_ms, "ocr": result.ocr_ms, "templates_and_resolution": result.templates_ms,
              "total": result.prepare_ms + result.ocr_ms + result.templates_ms}
    return {**record, "readings": readings, "recognition_ms": timing}


def preview_labels(record, frame_size):
    readings = ((tuple(row["crop_px"]), row["name"] or row["values"],
                 record["predictions"][row["prediction_index"]]["class"])
                for row in record["readings"] if row["crop_px"] and (row["name"] or row["values"]))
    return place_labels(readings, frame_size)


def preview(frame, record):
    image = annotate(frame, record)
    draw_labels(image, preview_labels(record, (image.shape[1], image.shape[0])))
    return image


def run_source(spec, recognizer, destination, *, train=False):
    path = Path(spec["source"] if train else spec["path"])
    digest = spec["source_sha256"] if train else spec["sha256"]
    archived = Path(spec["output"]) / "frames.jsonl" if train else Path(spec["per_frame_jsonl"])
    if sha256(path) != digest:
        raise ValueError(f"Source changed since detector replay: {path}")
    indices = {sample["frame"] for sample in spec["manual_screen_samples"]} if train else None
    group = spec["group"] if train else spec["monitor"].lower()
    name = path.parent.name if group == "sense" else path.stem
    folder = destination / group / name
    folder.mkdir(parents=True, exist_ok=False)
    rows = folder / "recognition.jsonl"
    video = folder / "annotated.mp4"
    size = tuple(spec["frame_size"])
    counts = Counter()
    proposed = Counter()
    decisions = Counter()
    icons = Counter()
    timings = []
    index = -1
    capture = cv2.VideoCapture(str(path), cv2.CAP_FFMPEG)
    with ExitStack() as stack:
        stack.callback(capture.release)
        if not capture.isOpened():
            raise ValueError(f"Could not open {path}")
        if not train:
            writer = AnnotatedVideo(video, size, spec["native_fps"])
            stack.callback(writer.close)
        stream = stack.enter_context(rows.open("x"))
        source_rows = stack.enter_context(archived.open())
        for index, line in enumerate(source_rows):
            ok, frame = capture.read()
            raw = json.loads(line)
            if not ok or frame.shape[:2] != size[::-1] or index != raw["frame"]:
                raise ValueError(f"Frame {index} does not match frozen source: {path}")
            if abs(capture.get(cv2.CAP_PROP_POS_MSEC) / 1000 - raw["video_time"]) > 0.000002:
                raise ValueError(f"Presentation time mismatch at {path} #{index}")
            if indices is not None and index not in indices:
                continue
            record = recognize_record(recognizer, frame, sample_record(frame, raw) if train else raw)
            timings.append(record["recognition_ms"])
            proposed.update(prediction["class"] for prediction in record["predictions"])
            for item in record["readings"]:
                kind = record["predictions"][item["prediction_index"]]["class"]
                decisions[item["decision"]] += 1
                if item["name"] is not None or item["values"] is not None:
                    counts[kind] += 1
                if item["decision"] == "icon":
                    icons[f"{kind}/{item['name'] or item['values']}"] += 1
            write_record(stream, record)
            image = preview(frame, record)
            if train:
                if not cv2.imwrite(str(folder / f"frame_{index}.png"), image):
                    raise ValueError(f"Could not write preview for {path} #{index}")
            else:
                writer.write(image, record["video_time"])
        if capture.grab() or index + 1 != spec["frames"]:
            raise ValueError(f"Frozen source count mismatch: {path}")
    if len(timings) != (len(indices) if train else spec["frames"]):
        raise ValueError(f"Recognition coverage mismatch: {path}")
    result = {"source": str(path), "source_sha256": digest, "source_predictions": str(archived),
              "source_predictions_sha256": sha256(archived), "recognition": str(rows), "frames": len(timings),
              "proposed": proposed, "non_null": counts, "decisions": decisions, "icons": icons,
              "recognition_ms": timing_summary(timings)}
    if train:
        result["sample_frames"] = sorted(indices)
        result["sample_previews"] = str(folder)
    else:
        result["annotated_video"] = str(video)
        result["verified_video"] = verify_video(video, rows, size)
    return result, timings


def timing_summary(timings):
    return {name: {"mean": float(np.mean(values)), "p95": float(np.percentile(values, 95))}
            for name in timings[0] for values in [[row[name] for row in timings]]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id")
    args = parser.parse_args()
    if not args.run_id or not args.run_id.replace("_", "").replace("-", "").isalnum():
        parser.error("Use an alphanumeric run ID with optional hyphens or underscores")
    os.environ.update({"OMP_THREAD_LIMIT": "1", "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1",
                       "PADDLE_PDX_CACHE_HOME": str(Path("outputs/v3_preflight/paddle_cache").resolve())})
    cv2.setNumThreads(1)
    if sha256(V3_CHECKPOINT) != V3_CHECKPOINT_SHA256:
        parser.error(f"Checkpoint hash mismatch: {V3_CHECKPOINT}")
    accepted = load_accepted(ACCEPTED)
    train = load_accepted(TRAIN)
    qualification = json.loads(QUALIFICATION.read_text())
    engine = qualification["ocr"]["PP-OCRv6 Tiny"]
    environment = qualification["environments"]["paddle_ocr_standalone"]
    executable = Path(environment["python"])
    lock = Path(environment["requirements"])
    installed = subprocess.check_output([str(executable), "-m", "pip", "--disable-pip-version-check", "freeze", "--all"])
    if sha256(lock) != environment["sha256"] or installed != lock.read_bytes():
        parser.error("Paddle dependencies differ from the frozen preflight environment")
    destination = RUNS / args.run_id
    destination.mkdir(exist_ok=False)
    summary = {"status": "running", "observation_only": True,
               "frozen_detector_run": str(ACCEPTED), "frozen_train_run": str(TRAIN),
               "detector_sha256": V3_CHECKPOINT_SHA256, "detector_settings": accepted["settings"],
               "ocr": {"model": CROP_MODEL, "file_sha256": CROP_MODEL_SHA256,
                       "versions": engine["versions"], "dependency_lock_sha256": environment["sha256"],
                       "backend": "recognition-only local Paddle worker", "device": "cpu", "precision": "fp32",
                       "threads": 1, "batch_size": CROP_BATCH_SIZE},
               "thresholds": {"text": TEXT_MINIMUM, "icon_score": ICON_MINIMUM, "icon_margin": ICON_MARGIN,
                              "triangle_arrow_score": TRIANGLE_ARROW_MINIMUM},
               "sources": [], "train_samples": []}
    started = perf_counter()
    try:
        templates = IconMatcher()
        summary["assets_sha256"] = {str(path): sha256(path) for path in templates.assets}
        package = Path("dmi_computer_vision/src/dmi")
        code = [Path(__file__).relative_to(Path.cwd()), package / "v3/recognition.py", package / "v3/paddle_worker.py",
                package / "shared/detection/icons.py"]
        summary["code_sha256"] = {str(path): sha256(path) for path in code}
        with ExitStack() as stack:
            ocr = PaddleCropWorker(executable, Path(engine["local_path"]))
            recognizer = CropRecognizer(ocr, templates)
            stack.callback(recognizer.close)
            for source_set, key in ((accepted, "sources"), (train, "train_samples")):
                timings = []
                for spec in source_set["sources"]:
                    result, times = run_source(spec, recognizer, destination, train=key == "train_samples")
                    summary[key].append(result)
                    timings.extend(times)
                    print(f"{result['source']}: {result['frames']} frames", flush=True)
                summary[f"{key}_recognition_ms"] = timing_summary(timings)
        summary["status"] = "complete"
    except BaseException as error:
        summary.update(status="failed", failure=f"{type(error).__name__}: {error}")
        raise
    finally:
        summary["wall_seconds"] = perf_counter() - started
        with (destination / "summary.json").open("x") as stream:
            json.dump(summary, stream, indent=2, allow_nan=False)
            stream.write("\n")


if __name__ == "__main__":
    main()
