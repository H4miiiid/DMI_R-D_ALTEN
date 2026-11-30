"""Sequential, offline-only comparison runner with source-scoped outputs."""

from collections import defaultdict
from dataclasses import asdict, replace
from hashlib import sha256 as digest_bytes
import math
from pathlib import Path
import re
from time import perf_counter

import cv2
import numpy as np

from dmi_computer_vision.src.dmi.shared.detection.icons import recognize_icons, _recognize, _rectify_region
from dmi_computer_vision.src.dmi.shared.mode_observation import _mask, _mode_templates
from dmi_computer_vision.src.dmi.shared.output.json_writer import write_record

from .encoding import AnnotatedVideo
from .inventory import receipts, sha256, video_properties
from .observations import Detector, Element, OCR, associate, center
from .occurrences import Frame, Occurrences
from .profiles import ProfileChecklist


def _icons(frame: np.ndarray, elements: list[Element]) -> list[Element]:
    regions = {}
    for index, element in enumerate(elements):
        if element.kind not in {"box", "icon"} and element.native_class != "icon":
            continue
        x1, y1, x2, y2 = element.box
        if x2 - x1 >= 3 and y2 - y1 >= 3:
            regions[index] = np.array(((x1, y1), (x2, y1), (x2, y2), (x1, y2)))
    if not regions:
        return elements
    matches = recognize_icons(frame, regions)
    templates = _mode_templates()
    # The legacy keys select template assets only. Every proposed region is measured at its own location.
    for index, quad in regions.items():
        crop = _rectify_region(frame, quad)
        if not crop.size:
            continue
        candidates = {matches[index]} if matches[index] else set()
        for template_family, yellow in (("box_14", False), ("box_16", True)):
            mask = _mask(crop, yellow)
            if mask.any():
                glyph = _recognize(cv2.cvtColor(mask, cv2.COLOR_GRAY2BGR), templates[template_family])
                if glyph is not None:
                    candidates.add(glyph)
        matches[index] = next(iter(candidates)) if len(candidates) == 1 else None
    return [replace(element, icon=matches[index]) if index in matches else element
            for index, element in enumerate(elements)]


def _annotate(frame: np.ndarray, raw: list[Element], held: list[Element]) -> np.ndarray:
    image = frame.copy()
    for elements, prefix, color in ((raw, "raw", (230, 190, 30)), (held, "held", (90, 220, 70))):
        for element in elements:
            x1, y1, x2, y2 = (round(value) for value in element.box)
            cv2.rectangle(image, (x1, y1), (x2, y2), color, 1)
            label = f"{prefix} {element.text or element.icon or element.native_class or element.kind}"
            cv2.putText(image, label, (x1, max(16, y1 - 4) if prefix == "raw" else y2 + 16),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.45, color, 1, cv2.LINE_AA)
    cv2.putText(image, "Offline analysis: raw (blue), held (green)", (12, 24),
                cv2.FONT_HERSHEY_SIMPLEX, 0.65, (240, 240, 240), 2, cv2.LINE_AA)
    return image


def _safe(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", value)[:80] or "source"


def run_recording(spec: dict, destination: Path, detector: Detector, ocr: OCR,
                  metadata: dict, checklist: ProfileChecklist | None = None) -> dict:
    """The caller owns and closes model adapters across all recordings."""
    path = Path(spec["path"])
    if not path.is_file() or sha256(path) != spec["sha256"]:
        raise ValueError(f"Source missing or changed since inventory: {path}")
    if spec["group"] not in {"sense", "twins"}:
        raise ValueError("Unsupported monitor group")
    started = perf_counter()
    capture = cv2.VideoCapture(str(path), cv2.CAP_FFMPEG)
    writer = None
    try:
        if not capture.isOpened():
            raise ValueError(f"Could not open {path}")
        width, height, _, fps = video_properties(capture)
        sidecar = path.with_name("processed_frames.jsonl")
        expected_receipt_hash = spec["sidecars"].get(sidecar.name)
        if expected_receipt_hash is not None and (not sidecar.is_file() or
                                                  sha256(sidecar) != expected_receipt_hash):
            raise ValueError(f"Receipt sidecar changed since inventory: {sidecar}")
        timing = receipts(sidecar, spec["decoded_frames"], annotated=path.name == "annotated.mp4"
                          ) if expected_receipt_hash else None
        if (width, height, fps) != (spec["width"], spec["height"], spec["native_fps"]):
            raise ValueError("Video properties differ from the frozen inventory")
        path_id = digest_bytes(str(path).encode()).hexdigest()[:12]
        target = destination / spec["group"] / f"{_safe(path.parent.name)}_{_safe(path.stem)}_{path_id}"
        target.mkdir(parents=True, exist_ok=False)
        video = target / "annotated.partial.mp4"
        writer = AnnotatedVideo(video, (width, height), fps)
        provenance = {key: spec[key] for key in ("path", "sha256", "group", "footage")
                      if key in spec}
        controllers = {}
        counts = defaultdict(int)
        total = defaultdict(float)
        # One-millisecond timing buckets with an overflow bucket at 10 seconds.
        histogram = defaultdict(lambda: np.zeros(10_001, dtype=np.int64))

        def save(snapshot: dict | None, display: str | None) -> None:
            if snapshot is None:
                return
            scope = "unassigned" if display is None else f"display_{_safe(display)}_{list(controllers).index(display)}"
            directory = target / scope
            directory.mkdir(exist_ok=True)
            with (directory / f"{snapshot['occurrence_id']}.json").open("x") as stream:
                write_record(stream, {**metadata, **snapshot, "schema_version": 1,
                                      "source": provenance, "display_id": display,
                                      "frame_size": [width, height], "native_fps": fps,
                                      "timestamp_basis": "receipt" if timing else
                                      "video_presentation_time" if spec["presentation_timestamps_valid"] else
                                      "frame_index/native_fps",
                                      "calibration_id": None, "calibration_status": "unavailable",
                                      "offline_observation_only": True, "action_ready": False})
            counts[snapshot["lock_state"]] += 1

        index = 0
        previous_video_time = -1.0
        with (target / "frames.partial.jsonl").open("x") as stream:
            while True:
                clock = perf_counter()
                ok, image = capture.read()
                decoded = perf_counter()
                if not ok:
                    break
                if image.shape[:2] != (height, width):
                    raise ValueError("Frame size changed within the frozen recording")
                controls = detector.detect(image)
                detected = perf_counter()
                words = ocr.read(image)
                recognized = perf_counter()
                elements = associate(controls, words)
                associated = perf_counter()
                elements = _icons(image, elements)
                matched = perf_counter()
                groups = defaultdict(list)
                for element in elements:
                    groups[element.display_id].append(element)
                # Physical display evidence is optional. Preserve unassigned observations in JSONL.
                displays = (groups.keys() | controllers.keys()) - {None}
                active = displays or {None}
                video_time = (max(0.0, capture.get(cv2.CAP_PROP_POS_MSEC) / 1000
                                  - spec["first_presentation_seconds"])
                              if spec["presentation_timestamps_valid"] else index / fps)
                if video_time <= previous_video_time:
                    raise ValueError("Non-increasing presentation timestamps")
                previous_video_time = video_time
                timestamp = timing[index] if timing and index < len(timing) else video_time
                for display in sorted(active, key=lambda key: key or ""):
                    if display not in controllers:
                        controllers[display] = Occurrences(checklist)
                    controller = controllers[display]
                    frame = Frame(index, video_time, timestamp, groups[display])
                    save(controller.update(frame), display)
                if None in controllers and None not in active:
                    save(controllers[None].finish(), None)
                analyzed = perf_counter()
                durations = {
                    "decode": decoded - clock, "detector": detected - decoded,
                    "ocr": recognized - detected, "association": associated - recognized,
                    "templates": matched - associated, "lock_and_export": analyzed - matched,
                    "analysis": analyzed - decoded,
                }
                durations.update(getattr(ocr, "last_seconds", {}))
                held = [element for key in active for element in controllers[key].lock.elements]
                writer.write(_annotate(image, elements, held), video_time)
                durations["annotation_and_encode"] = perf_counter() - analyzed
                for name, seconds in durations.items():
                    total[name] += seconds
                    histogram[name][min(10_000, int(seconds * 1000))] += 1
                write_record(stream, {"frame": index, "timestamp": timestamp, "video_time": video_time,
                                      "detector": [asdict(item) for item in controls],
                                      "ocr": [asdict(word) for word in words],
                                      "elements": [{**asdict(item), "text": item.text, "center": center(item.box)}
                                                   for item in elements],
                                      "seconds": durations})
                index += 1
        if index != spec["decoded_frames"]:
            raise RuntimeError(f"Decoded {index} frames; expected {spec['decoded_frames']}")
        for display, controller in controllers.items():
            save(controller.finish(), display)
        completed_writer, writer = writer, None
        completed_writer.close()
        video.rename(target / "annotated.mp4")
        (target / "frames.partial.jsonl").rename(target / "frames.jsonl")
        p95_bins = {name: int(np.searchsorted(values.cumsum(), math.ceil(index * 0.95)))
                    for name, values in histogram.items()}
        return {"path": str(target), "frames": index, "locks": dict(counts),
                "p95_seconds_upper_bound": {name: (bucket + 1) / 1000 if bucket < 10_000 else None
                                             for name, bucket in p95_bins.items()},
                "analysis_frames_per_second": index / total["analysis"],
                "mean_seconds": {name: seconds / index for name, seconds in total.items()},
                "total_seconds": perf_counter() - started}
    finally:
        capture.release()
        if writer is not None:
            writer.close()
