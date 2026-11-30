"""Read-only video and receipt discovery for the frozen comparison manifest."""

from hashlib import file_digest
import json
import math
from pathlib import Path

import cv2


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def video_properties(capture: cv2.VideoCapture) -> tuple[int, int, int, float]:
    width, height, count, fps = (capture.get(key) for key in (
        cv2.CAP_PROP_FRAME_WIDTH, cv2.CAP_PROP_FRAME_HEIGHT,
        cv2.CAP_PROP_FRAME_COUNT, cv2.CAP_PROP_FPS,
    ))
    if not all(math.isfinite(value) and value > 0 for value in (width, height, count, fps)):
        raise ValueError("Missing video dimensions, frame count or FPS")
    if not all(value.is_integer() for value in (width, height, count)):
        raise ValueError("Expected integer dimensions and frame count")
    return int(width), int(height), int(count), fps


def receipts(path: Path, count: int, *, annotated: bool = False) -> list[float] | None:
    """Accept receipts only when every encoded frame has an ordered timestamp."""
    if not path.is_file():
        return None
    with path.open() as stream:
        rows = [json.loads(line) for line in stream]
    index_key = "processed_frame_index" if annotated else "frame_index"
    if len(rows) != count or any(row.get(index_key) != i for i, row in enumerate(rows)):
        return None
    time_key = "received_at_monotonic" if annotated else "elapsed_receipt_seconds"
    times = [row.get(time_key) for row in rows]
    if not all(type(t) in (float, int) and math.isfinite(t) and t >= 0 for t in times):
        return None
    if any(a >= b for a, b in zip(times, times[1:])):
        return None
    return [timestamp - times[0] for timestamp in times]


def inspect_video(path: Path) -> tuple[dict, list]:
    capture = cv2.VideoCapture(str(path), cv2.CAP_FFMPEG)
    try:
        if not capture.isOpened():
            raise ValueError(f"Could not open {path}")
        width, height, count, fps = video_properties(capture)
        samples = {}
        decoded = 0
        last = None
        previous = first_time = None
        min_step = max_step = None
        valid_presentation_times = True
        while True:
            ok, frame = capture.read()
            if not ok:
                break
            if frame.shape[:2] != (height, width):
                raise ValueError(f"Frame dimensions changed at {decoded} in {path}")
            timestamp = capture.get(cv2.CAP_PROP_POS_MSEC) / 1000
            if first_time is None:
                first_time = timestamp
            if not math.isfinite(timestamp) or (previous is not None and timestamp <= previous):
                valid_presentation_times = False
            if previous is not None:
                step = timestamp - previous
                min_step = step if min_step is None else min(min_step, step)
                max_step = step if max_step is None else max(max_step, step)
            previous = timestamp
            if decoded in (0, count // 2):
                samples[decoded] = frame
            last = frame
            decoded += 1
        if last is None:
            raise ValueError(f"No readable frames in {path}")
        samples[decoded - 1] = last
        if decoded != count:
            # Compute the midpoint of the readable span if the container count disagrees.
            middle = decoded // 2
            if middle not in samples:
                capture.release()
                capture = cv2.VideoCapture(str(path), cv2.CAP_FFMPEG)
                for index in range(middle + 1):
                    ok, frame = capture.read()
                    if not ok:
                        raise ValueError(f"Could not re-read frame {index} in {path}")
                samples[middle] = frame
            samples = {index: samples[index] for index in {0, middle, decoded - 1}}
        indices = sorted(samples)
        frames = [samples[index] for index in indices]
    finally:
        capture.release()
    sidecar = path.with_name("processed_frames.jsonl")
    timing = receipts(sidecar, decoded, annotated=path.name == "annotated.mp4")
    gaps = [b - a for a, b in zip(timing, timing[1:])] if timing else []
    return {
        "sha256": sha256(path), "width": width, "height": height,
        "declared_frames": count, "decoded_frames": decoded, "native_fps": fps, "inspected_indices": indices,
        "receipt_status": ("complete" if timing else "invalid_or_unaligned"
                           if sidecar.is_file() else "missing"),
        "receipt_max_gap_seconds": max(gaps, default=None),
        "presentation_timestamps_valid": valid_presentation_times,
        "first_presentation_seconds": first_time if valid_presentation_times else None,
        "presentation_step_range_seconds": [min_step, max_step] if valid_presentation_times else None,
        "sidecars": {p.name: sha256(p) for p in (
            sidecar, path.with_name("session.json"), path.with_name("results.jsonl"),
        ) if p.is_file()},
    }, frames


def discover(root: Path):
    for group in ("sense", "twins"):
        directory = root / group
        if not directory.is_dir():
            raise FileNotFoundError(directory)
        for path in sorted(directory.rglob("*.mp4")):
            if path.name == "annotated.mp4" and path.with_name("raw.mp4").is_file():
                continue
            yield group, path
