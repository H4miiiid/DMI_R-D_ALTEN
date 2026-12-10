"""Build and atomically stage a V3 observation-only snapshot."""

from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

import cv2

from .capture import CAPTURE_SECONDS, INTERVAL_SECONDS, CaptureEnd, Sample, SamplingTarget
from .calibration_store import ManagedCalibration
from .observations import Monitor
from .projection import SenseProjector
from .reduction import reduce_samples

SCHEMA_VERSION = 3
GENERIC_SCHEMA_VERSION = 4


def _slot(target: SamplingTarget, sample: Sample | None) -> dict:
    item = {"interval": target.index, "target_seconds": target.target, "interval_end_seconds": target.end}
    if sample is None:
        return dict(item, status="missed")
    analysis = sample.analysis
    item.update(status=("recognized" if sample.recognition_offset_seconds is not None else
                        "detected" if analysis is not None else "acquired"),
                frame_id=sample.frame_id, source_seconds=sample.source_seconds,
                capture_offset_seconds=sample.capture_offset_seconds, frame_size=list(sample.frame_size),
                detection_offset_seconds=sample.detection_offset_seconds,
                recognition_offset_seconds=sample.recognition_offset_seconds,
                timing_ms={"acquisition": sample.acquisition_ms, **(analysis.timing_ms if analysis else {})})
    if analysis is not None:
        titles = []
        for decision in analysis.title_decisions:
            proposal = analysis.title_proposals.get(decision.prediction_index)
            title = dict(asdict(decision), matching_displays=list(decision.matching_displays))
            if proposal is not None:
                title.update(box_px=list(proposal.box), confidence=proposal.detection_confidence)
            titles.append(title)
        item.update(display_scopes=[{"display_id": scope.display_id, "polygon": [list(p) for p in scope.polygon]}
                                    for scope in analysis.scopes],
                    display_geometry=analysis.display_geometry,
                    title_decisions=titles,
                    letterbox=asdict(analysis.transform) if analysis.transform else None,
                    unassigned=[{"class": reading.element.native_class, "box_px": list(reading.element.box),
                                 "confidence": reading.element.detection_confidence}
                                for reading in analysis.readings if reading.element.display_id is None])
    return item


def build_snapshot(capture_id: str, monitor: Monitor, source: dict, detector: dict, seed: int,
                   targets: tuple[SamplingTarget, ...], samples: dict[int, Sample], ending: CaptureEnd,
                   *, paced: bool, sense_projector: SenseProjector | None = None,
                   crop_directory: Path | None = None, monitor_metadata: dict | None = None,
                   managed_calibration: ManagedCalibration | None = None) -> tuple[dict, dict]:
    ordered = [samples[index] for index in sorted(samples)]
    generic = monitor == "GENERIC"
    displays, rows, evidence, unfamiliar = reduce_samples(ordered, retain_unassigned=generic)
    counts = Counter(row["class"] for row in rows if row["geometry_confirmed"])
    first_observation = next((sample.detection_offset_seconds for sample in ordered
                              if sample.detection_offset_seconds is not None
                              and sample.analysis is not None and sample.analysis.readings), None)
    calibration = {"status": "unavailable", "id": None}
    if monitor == "SENSE" and sense_projector is not None:
        calibration = sense_projector.apply(rows)
    snapshot = {
        "schema_version": GENERIC_SCHEMA_VERSION if generic else SCHEMA_VERSION,
        "capture_id": capture_id, "monitor_type": monitor,
        "source": source, "observation_only": True, "detector": detector,
        "frame_basis": {"coordinates": "native_pixels", "size": list(ordered[0].frame_size) if ordered else
                        source.get("frame_size"), "rotation_clockwise": 0, "mirror_horizontal": False},
        "status": "partial", "reason": ending.reason, "failure": ending.failure,
        "coverage": {"status": "unknown", "basis": "no_independent_checklist",
                     "geometry_confirmed_by_class": counts},
        "calibration": calibration,
        "sampling": {"seed": seed, "clock_basis": "monotonic" if paced else "recorded_presentation_time",
                     "window_seconds": CAPTURE_SECONDS, "interval_seconds": INTERVAL_SECONDS,
                     "end_offset_seconds": ending.offset_seconds, "target_count": len(targets),
                     "acquired_count": len(samples), "missed_intervals": len(targets) - len(samples),
                     "detected_count": sum(sample.analysis is not None for sample in ordered),
                     "recognized_count": sum(sample.recognition_offset_seconds is not None for sample in ordered),
                     "time_to_first_observation_ms": first_observation * 1000 if first_observation is not None else None},
        "elements": rows,
    }
    if generic:
        identity = monitor_metadata or {"requested": monitor, "profile": None}
        snapshot["monitor_type"] = identity["requested"]
        snapshot["monitor_profile"] = identity["profile"]
        snapshot["detection_mode"] = ("full_frame" if not displays else
                                      "profile" if identity.get("manual_layout") else "automatic")
        snapshot["display_calibrations"] = {page["display_id"]: {"status": "unavailable", "id": None}
                                             for page in displays}
        if managed_calibration is not None:
            states = snapshot["display_calibrations"]
            states.update({key: dict(value) for key, value in managed_calibration.states.items()})
            if ending.failure:
                for state in states.values():
                    state["reason"] = "capture_invalidated"
            else:
                managed_calibration.apply(rows, states, ordered)
            available = [state for state in states.values() if state["status"] == "available"]
            if available:
                status = "available" if len(available) == len(states) else "partial"
                snapshot["calibration"] = {"status": status, "id": available[0]["id"] if len(states) == 1 else None}
    diagnostics = {"capture_id": capture_id, "slots": [_slot(target, samples.get(target.index)) for target in targets],
                   "displays": displays, "element_evidence": evidence, "unfamiliar_icons": []}
    if crop_directory is not None and unfamiliar:
        for row in rows:
            element_id = row["element_id"]
            if (candidate := unfamiliar.get(element_id)) is None:
                continue
            frame_id, crop = candidate
            path = crop_directory / f"{element_id}.png"
            try:
                crop_directory.mkdir(exist_ok=True)
                if not cv2.imwrite(str(path), crop.image):
                    raise OSError("Could not write PNG")
            except (cv2.error, OSError) as error:
                diagnostics.setdefault("unfamiliar_icon_errors", []).append(
                    {"element_id": element_id, "error": str(error)})
                continue
            diagnostics["unfamiliar_icons"].append(
                {"element_id": element_id, "display_id": row["display_id"], "frame_id": frame_id,
                 "box_px": list(crop.box_px),
                 "color": crop.color, "path": str(path.resolve())})
    return snapshot, diagnostics


@contextmanager
def stage_snapshot(path: Path, snapshot: dict):
    """Write all JSON to a sibling file before making it visible under its final name."""
    temporary = None
    try:
        with NamedTemporaryFile("w", dir=path.parent, prefix=f".{path.stem}.", suffix=".tmp",
                                encoding="utf-8", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(snapshot, stream, indent=2, ensure_ascii=False, allow_nan=False)
            stream.write("\n")
        yield temporary
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
