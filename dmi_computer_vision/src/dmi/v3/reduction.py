"""Associate native detections within a capture's latest display occurrences."""

from collections import Counter
from dataclasses import asdict, dataclass, field
from math import dist
from statistics import fmean, median

import cv2
import numpy as np

from .capture import Sample
from .locking import CENTER_TOLERANCE
from .observations import Box, DisplayScope, Element, box_iou, center
from .recognition import Reading, UnfamiliarIcon

GEOMETRY_SAMPLES = 3
READING_SAMPLES = 2
UNFAMILIAR_SIMILARITY = 0.90
CENTRE_CLASSES = {"button", "input field"}
MINIMUM_DISPLAY_IOU = 0.94
MINIMUM_TRACK_IOU = 0.70


def _compatible(one: Box, other: Box, kind: str | None, *, layout: bool = False) -> bool:
    width = min(one[2] - one[0], other[2] - other[0])
    height = min(one[3] - one[1], other[3] - other[1])
    x_limit = y_limit = CENTER_TOLERANCE
    if kind == "title":
        # A long title bar's detected ends move more than its baseline.
        x_limit = max(x_limit, width * 0.025)
        y_limit = max(y_limit, height * 0.1)
    elif layout:
        x_limit = y_limit = max(x_limit, min(width, height) * 0.2)
    return (all(abs(a - b) <= limit for a, b, limit in zip(center(one), center(other), (x_limit, y_limit)))
            and all(abs(a - b) <= 2 * limit for a, b, limit in zip(one, other, (x_limit, y_limit) * 2)))


def _display_iou(one: DisplayScope, other: DisplayScope) -> float:
    a, b = (np.asarray(scope.polygon, dtype=np.float32) for scope in (one, other))
    overlap, _ = cv2.intersectConvexConvex(a, b)
    return overlap / (cv2.contourArea(a) + cv2.contourArea(b) - overlap)


@dataclass(frozen=True)
class Evidence:
    index: int
    frame_id: int
    reading: Reading
    unfamiliar: UnfamiliarIcon | None = None


def _track_box(items: list[Evidence]) -> Box:
    return tuple(median(edges) for edges in zip(*(item.reading.element.box for item in items)))


@dataclass
class Track:
    evidence: list[Evidence]

    def _reading(self, supporting: list[Evidence], key: str, index: int) -> tuple[str | None, list[int]]:
        valid = [(value, item) for item in supporting if (value := getattr(item.reading, key)) is not None]
        if not valid:
            return None, []
        if self.evidence[-1].reading.element.native_class == "input field":
            value, latest = valid[-1]
            if latest.index < index - 1:
                return None, []
            # A change resets content votes on the same field geometry.
            for previous in range(len(valid) - 2, -1, -1):
                if valid[previous][0] != value:
                    valid = valid[previous + 1:]
                    break
        value, count = Counter(value for value, _ in valid).most_common(1)[0]
        if count < READING_SAMPLES or count * 2 <= len(valid):
            return None, []
        return value, [item.frame_id for text, item in valid if text == value]

    def record(self, index: int) -> tuple[dict, dict, tuple[int, UnfamiliarIcon] | None]:
        latest = self.evidence[-1]
        element = latest.reading.element
        kind = element.native_class
        box = _track_box(self.evidence)
        supporting = [item for item in self.evidence if _compatible(box, item.reading.element.box, kind)]
        if latest not in supporting:
            supporting = [item for item in self.evidence if _compatible(element.box, item.reading.element.box, kind)]
        box = _track_box(supporting)
        if any(not _compatible(box, item.reading.element.box, kind) for item in supporting):
            supporting = [latest]
        # The median is an association anchor. Averaging the supporting box edges
        # yields the same centre as averaging the supporting native centres.
        box = tuple(fmean(edges) for edges in zip(*(item.reading.element.box for item in supporting)))
        reading_key = "name" if kind in {"title", "button"} else "values"
        value, reading_frames = self._reading(supporting, reading_key, index)
        unfamiliar = None
        # A final detection-only sample supplies geometry but no glyph evidence.
        completed = [item for item in supporting if item.reading.decision != "pending"]
        if len(completed) >= 2:
            previous, recent = completed[-2:]
            one, two = previous.unfamiliar, recent.unfamiliar
            if (recent.index >= index - 1 and previous.frame_id != recent.frame_id
                    and one is not None and two is not None
                    and one.color == two.color
                    and float(one.vector @ two.vector) >= UNFAMILIAR_SIMILARITY):
                unfamiliar = recent.frame_id, two
                value, reading_frames = None, []
        scores = [item.reading.element.detection_confidence for item in supporting
                  if item.reading.element.detection_confidence is not None]
        row = {
            "class": kind, "display_id": element.display_id, "name": None, "values": None,
            "box_px": list(box), "confidence": median(scores) if scores else None, reading_key: value,
            "geometry_confirmed": len(supporting) >= GEOMETRY_SAMPLES,
        }
        if kind in CENTRE_CLASSES:
            row.update(centre_px=[round(coordinate) for coordinate in center(box)], centre_mm=None)
        evidence = {
            "geometry_sample_count": len(supporting),
            "geometry_frame_ids": [item.frame_id for item in supporting],
            "geometry_jitter_px": max(dist(center(box), center(item.reading.element.box)) for item in supporting),
            "reading_frame_ids": reading_frames,
            "observations": [
                {"frame_id": item.frame_id, "box_px": list(item.reading.element.box),
                 "detector_confidence": item.reading.element.detection_confidence,
                 "name": item.reading.name, "values": item.reading.values,
                 "decision": item.reading.decision,
                 "crop_px": list(item.reading.crop_px) if item.reading.crop_px is not None else None,
                 "ocr": [dict(asdict(word), box=list(word.box)) for word in item.reading.ocr],
                 "templates": [asdict(icon) for icon in item.reading.icons]}
                for item in self.evidence
            ],
        }
        return row, evidence, unfamiliar


def _layout(readings: list[Reading]) -> list[tuple[str, Box]]:
    return [(reading.element.native_class, reading.element.box) for reading in readings
            if reading.element.native_class in CENTRE_CLASSES]


@dataclass
class Occurrence:
    scope: DisplayScope | None
    start_frame: int
    end_frame: int
    boundary_reason: str
    title: Reading | None = None
    layout: list[tuple[str, Box]] = field(default_factory=list)
    tracks: list[Track] = field(default_factory=list)

    def boundary(self, scope: DisplayScope | None, title: Reading | None,
                 layout: list[tuple[str, Box]]) -> str | None:
        if self.scope is not None and scope is not None and _display_iou(self.scope, scope) < MINIMUM_DISPLAY_IOU:
            return "display_changed"
        old_title = self.title
        if title is not None and old_title is not None:
            if old_title.name and title.name and old_title.name.casefold() != title.name.casefold():
                return "title_changed"
            if not _compatible(old_title.element.box, title.element.box, "title"):
                return "title_geometry_changed"
        # Compare layout as well, including display pages without a readable title.
        smaller, larger = sorted((self.layout, layout), key=len)
        if len(smaller) < GEOMETRY_SAMPLES:
            return None
        matched = sum(any(kind == other_kind and _compatible(box, other_box, kind, layout=True)
                          for other_kind, other_box in larger)
                      for kind, box in smaller)
        return "layout_changed" if matched * 2 < len(smaller) else None

    def update(self, sample: Sample, index: int, readings: list[Reading],
               unfamiliar: dict[Element, UnfamiliarIcon]) -> None:
        self.end_frame = sample.frame_id
        references = [(track.evidence[-1].reading.element, _track_box(track.evidence)) for track in self.tracks]
        # Strong overlap keeps an element's identity through crop jitter. Only the
        # tighter geometry agreement in Track.record contributes to the average.
        candidates = [
            [offset for offset, (latest, box) in enumerate(references)
             if latest.native_class == reading.element.native_class
             and (_compatible(box, reading.element.box, latest.native_class)
                  or box_iou(latest.box, reading.element.box) >= MINIMUM_TRACK_IOU)]
            for reading in readings
        ]
        claims = Counter(offset for matches in candidates for offset in matches)
        new_tracks = []
        for reading, matches in zip(readings, candidates, strict=True):
            current = Evidence(index, sample.frame_id, reading, unfamiliar.get(reading.element))
            if matches and len(matches) == 1 and claims[matches[0]] == 1:
                self.tracks[matches[0]].evidence.append(current)
            else:
                new_tracks.append(Track([current]))
        # Competing assignments cannot keep stale evidence active on this frame.
        contested = {offset for matches in candidates for offset in matches
                     if len(matches) > 1 or claims[offset] > 1}
        self.tracks = [track for offset, track in enumerate(self.tracks) if offset not in contested]
        self.tracks.extend(new_tracks)


def reduce_samples(samples: list[Sample], *, retain_unassigned: bool = False) -> tuple[
    list[dict], list[dict], list[dict], dict[str, tuple[int, UnfamiliarIcon]]
]:
    current: dict[str | None, Occurrence] = {}
    previous_displays = set()
    index = -1
    for sample in samples:
        analysis = sample.analysis
        if analysis is None:
            continue
        index += 1
        selected = {decision.display_id for decision in analysis.title_decisions if decision.status == "selected"}
        ambiguous = {display for decision in analysis.title_decisions if decision.status == "ambiguous_scope"
                     for display in decision.matching_displays} - selected
        scopes: dict[str | None, DisplayScope | None] = {
            scope.display_id: scope for scope in analysis.scopes if retain_unassigned or scope.display_id not in ambiguous
        }
        if retain_unassigned:
            if previous_displays != scopes.keys():
                current.clear()
            previous_displays = set(scopes)
            scopes[None] = None
        current = {key: occurrence for key, occurrence in current.items() if key in scopes}
        for key, scope in scopes.items():
            readings = [reading for reading in analysis.readings if reading.element.display_id == key]
            # Unassigned titles can belong to different displays on the same frame.
            title = next((reading for reading in readings if reading.element.native_class == "title"),
                         None) if key is not None else None
            layout = _layout(readings)
            occurrence = current.get(key)
            boundary = "scope_observed" if occurrence is None else occurrence.boundary(scope, title, layout)
            if boundary is not None:
                occurrence = current[key] = Occurrence(scope, sample.frame_id, sample.frame_id, boundary)
            if title is not None and (title.name or occurrence.title is None):
                occurrence.title = title
            if layout:
                occurrence.layout = layout
            occurrence.update(sample, index, readings, analysis.unfamiliar)

    pages, rows, evidence = [], [], []
    unfamiliar = {}
    for display_id, occurrence in sorted(current.items(), key=lambda item: (item[0] is None, item[0] or "")):
        occurrence_id = f"{display_id or 'unassigned'}_{occurrence.start_frame}"
        if display_id is not None:
            pages.append({"display_id": display_id, "occurrence_id": occurrence_id,
                          "first_frame_id": occurrence.start_frame, "last_frame_id": occurrence.end_frame,
                          "boundary_reason": occurrence.boundary_reason})
        for track in occurrence.tracks:
            row, support, crop = track.record(index)
            element_id = f"element_{len(rows) + 1:03}"
            rows.append({"element_id": element_id, **row})
            evidence.append({"element_id": element_id, "occurrence_id": occurrence_id, **support})
            if crop is not None:
                unfamiliar[element_id] = crop
    return pages, rows, evidence, unfamiliar
