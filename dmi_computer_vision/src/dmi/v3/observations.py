"""Original-frame detector and OCR observations and their spatial association."""

from dataclasses import dataclass, replace
import math
from typing import Literal, Protocol, Sequence

import cv2
import numpy as np

Box = tuple[float, float, float, float]
Point = tuple[float, float]
Monitor = Literal["SENSE", "TWINS", "GENERIC"]
TITLE_DISPLAY_COVERAGE = 0.80
SENSE_SCOPE_EDGE = 512
SENSE_SCOPE_RETRY_EDGE = 960
TWINS_SCOPE_EDGE = 1152


def normalize(text: str | None) -> str | None:
    if text is None:
        return None
    return " ".join(text.split()) or None


@dataclass(frozen=True)
class ImageTransform:
    scale_x: float
    scale_y: float
    pad_x: float = 0.0
    pad_y: float = 0.0

    def to_original(self, box: Box, size: tuple[int, int]) -> Box | None:
        if not all(math.isfinite(value) for value in (
            *box, self.scale_x, self.scale_y, self.pad_x, self.pad_y,
        )) or min(self.scale_x, self.scale_y) <= 0:
            raise ValueError("Invalid image transform or box")
        width, height = size
        left, top, right, bottom = box
        x1 = max(0.0, (left - self.pad_x) / self.scale_x)
        y1 = max(0.0, (top - self.pad_y) / self.scale_y)
        x2 = min(float(width), (right - self.pad_x) / self.scale_x)
        y2 = min(float(height), (bottom - self.pad_y) / self.scale_y)
        return (x1, y1, x2, y2) if x1 < x2 and y1 < y2 else None


def center(box: Box) -> tuple[float, float]:
    x1, y1, x2, y2 = box
    return (x1 + x2) / 2, (y1 + y2) / 2


@dataclass(frozen=True)
class Element:
    box: Box
    native_class: str | None
    kind: str
    detection_confidence: float | None = None
    raw_text: str | None = None
    ocr_confidence: float | None = None
    semantic_id: str | None = None
    display_id: str | None = None
    parent_id: str | None = None
    region: str | None = None
    value: str | None = None
    enabled: bool | None = None
    icon: str | None = None

    @property
    def text(self) -> str | None:
        return normalize(self.raw_text)

    @property
    def centre_px(self) -> Point | None:
        if self.native_class in {"button", "input field"}:
            return center(self.box)
        return None


@dataclass(frozen=True)
class DetectionFrame:
    frame_size: tuple[int, int]  # width, height
    transform: ImageTransform
    predictions: tuple[Element, ...]


@dataclass(frozen=True)
class DisplayScope:
    display_id: str
    polygon: tuple[Point, ...]  # convex perimeter in native pixels

    def __post_init__(self) -> None:
        contour = np.asarray(self.polygon, dtype=np.float32)
        if (not self.display_id or len(contour) < 3 or contour.shape != (len(contour), 2)
                or not np.isfinite(contour).all() or not cv2.isContourConvex(contour)):
            raise ValueError("A display scope requires an ID and a finite convex polygon")


@dataclass(frozen=True)
class TitleDecision:
    prediction_index: int
    status: str
    display_id: str | None = None
    matching_displays: tuple[str, ...] = ()


@dataclass(frozen=True)
class TitleSelection:
    elements: tuple[Element, ...]
    decisions: tuple[TitleDecision, ...]


def _sense_boundary(frame: np.ndarray) -> tuple[np.ndarray | None, str]:
    """Measure the single physical SENSE surface without fitting a page divider."""
    from ..shared.detection.display_geometry import _connected_surface_corners, _odd_kernel_size

    height, width = frame.shape[:2]
    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    blue_seed = cv2.inRange(hsv, (92, 80, 8), (118, 255, 255))
    broad = cv2.inRange(hsv, (85, 40, 18), (125, 255, 255))
    size = _odd_kernel_size(min(height, width) * 0.01, minimum=3)
    broad = cv2.morphologyEx(broad, cv2.MORPH_CLOSE, np.ones((size, size), np.uint8), iterations=2)
    broad = cv2.morphologyEx(broad, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    contours, _ = cv2.findContours(broad, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    candidates = []
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        if cv2.contourArea(contour) < height * width * 0.1 or not 1.05 < w / h < 2.1:
            continue
        mask = np.zeros((h, w), np.uint8)
        cv2.drawContours(mask, [contour - (x, y)], -1, 255, -1)
        if np.count_nonzero(blue_seed[y:y + h, x:x + w] & mask) >= w * h * 0.25:
            candidates.append(contour)

    if not candidates:
        return None, "no_surface"
    if len(candidates) > 1:
        return None, "ambiguous_surface"
    contour, = candidates
    x, y, w, h = cv2.boundingRect(contour)
    if x <= 2 or y <= 2 or x + w >= width - 2 or y + h >= height - 2:
        return None, "unobserved_boundary"
    corners = _connected_surface_corners(frame, contour)
    return corners, "" if corners is not None else "invalid_surface"


def _measure_display_scopes(frame: np.ndarray, monitor: Monitor,
                            max_edge: int) -> tuple[tuple[DisplayScope, ...], dict[str, str]]:
    from ..shared.detection.display_geometry import detect_displays

    height, width = frame.shape[:2]
    scale = min(1.0, max_edge / max(height, width))
    size = (max(1, round(width * scale)), max(1, round(height * scale)))
    image = frame if size == (width, height) else cv2.resize(frame, size, interpolation=cv2.INTER_AREA)
    ratio = np.array([width / size[0], height / size[1]])

    def native_scope(display_id: str, corners: np.ndarray) -> DisplayScope:
        native = (corners + 0.5) * ratio - 0.5
        return DisplayScope(display_id, tuple(map(tuple, native.tolist())))

    if monitor == "SENSE":
        corners, reason = _sense_boundary(image)
        diagnostics = {"path": "physical_surface", "reason": reason}
        scopes = (native_scope("sense", corners),) if corners is not None else ()
    else:
        diagnostics = {}
        displays = detect_displays(image, diagnostics=diagnostics)
        scopes = ()
        if diagnostics.get("path") in {"separated", "partial"}:
            scopes = tuple(native_scope(f"twins_{side}", geometry.corners)
                           for side, geometry in displays.items() if geometry is not None)
    diagnostics["measurement_size"] = f"{size[0]}x{size[1]}"
    return scopes, diagnostics


def display_scopes(frame: np.ndarray, monitor: Monitor) -> tuple[tuple[DisplayScope, ...], dict[str, str]]:
    """Measure current-frame display boundaries and return native-pixel scopes."""
    if monitor == "GENERIC":
        return (), {"path": "full_frame", "reason": "unassigned_geometry"}
    if monitor not in {"SENSE", "TWINS"}:
        raise ValueError(f"Unsupported monitor type: {monitor}")
    native_edge = max(frame.shape[:2])
    if monitor == "SENSE":
        edge, retry_edge, expected = SENSE_SCOPE_EDGE, SENSE_SCOPE_RETRY_EDGE, 1
    else:
        edge, retry_edge, expected = TWINS_SCOPE_EDGE, native_edge, 2
    scopes, diagnostics = _measure_display_scopes(frame, monitor, edge)
    if len(scopes) < expected and min(native_edge, retry_edge) > edge:
        retry_scopes, retry = _measure_display_scopes(frame, monitor, retry_edge)
        retry["retried_from"] = diagnostics["measurement_size"]
        return retry_scopes, retry
    return scopes, diagnostics


def automatic_display_scopes(frame: np.ndarray) -> tuple[DisplayScope, ...]:
    """Propose well-contained, nonoverlapping quadrilaterals in native pixels."""
    height, width = frame.shape[:2]
    scale = min(1.0, 512 / max(height, width))
    size = (max(1, round(width * scale)), max(1, round(height * scale)))
    small = cv2.resize(frame, size, interpolation=cv2.INTER_AREA)
    edges = cv2.Canny(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), 50, 150)
    contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    candidates = []
    for contour in sorted(contours, key=cv2.contourArea, reverse=True):
        area = cv2.contourArea(contour)
        if area < 0.08 * size[0] * size[1]:
            break
        corners = cv2.approxPolyDP(contour, 0.02 * cv2.arcLength(contour, True), True)
        if len(corners) != 4 or not cv2.isContourConvex(corners):
            continue
        x, y, w, h = cv2.boundingRect(corners)
        if x <= 2 or y <= 2 or x + w >= size[0] - 2 or y + h >= size[1] - 2 or area < 0.65 * w * h:
            continue
        polygon = corners.reshape(4, 2).astype(np.float32)
        box = (x, y, x + w, y + h)
        if any(box_iou(box, other) >= 0.85 for other, _ in candidates):
            continue
        if any(cv2.intersectConvexConvex(polygon, prior)[0] > 1 for _, prior in candidates):
            return ()
        candidates.append((box, polygon))
    ratio = np.array([width / size[0], height / size[1]])
    return tuple(DisplayScope(f"auto_{index:02}", tuple(map(tuple, ((polygon + 0.5) * ratio - 0.5).tolist())))
                 for index, (_, polygon) in enumerate(sorted(candidates, key=lambda item: item[0]), 1))


def _box_polygon(box: Box) -> np.ndarray:
    left, top, right, bottom = box
    return np.asarray(((left, top), (right, top), (right, bottom), (left, bottom)), dtype=np.float32)


def _overlaps(box: Box, other: Box) -> bool:
    return (max(box[0], other[0]) < min(box[2], other[2])
            and max(box[1], other[1]) < min(box[3], other[3]))


def box_iou(one: Box, other: Box) -> float:
    width = max(0, min(one[2], other[2]) - max(one[0], other[0]))
    height = max(0, min(one[3], other[3]) - max(one[1], other[1]))
    overlap = width * height
    area = (one[2] - one[0]) * (one[3] - one[1]) + (other[2] - other[0]) * (other[3] - other[1])
    return overlap / (area - overlap) if overlap else 0.0


def select_unassigned_titles(predictions: Sequence[Element], *,
                             exclusions: Sequence[Box] = ()) -> TitleSelection:
    """Keep distinct title proposals when no screen membership is known."""
    ranked = []
    decisions = {}
    for index, element in enumerate(predictions):
        if element.native_class != "title":
            continue
        if any(_overlaps(element.box, exclusion) for exclusion in exclusions):
            decisions[index] = TitleDecision(index, "excluded_overlay")
            continue
        score = element.detection_confidence
        if score is None or not math.isfinite(score):
            decisions[index] = TitleDecision(index, "invalid_confidence")
            continue
        ranked.append((-score, element.box, index))

    kept = {}
    for _, box, index in sorted(ranked):
        if any(box_iou(box, other.box) >= 0.5 for other in kept.values()):
            decisions[index] = TitleDecision(index, "duplicate_title")
        else:
            kept[index] = replace(predictions[index], display_id=None)
            decisions[index] = TitleDecision(index, "selected")
    elements = tuple(kept.get(index, element) for index, element in enumerate(predictions)
                     if index not in decisions or index in kept)
    return TitleSelection(elements, tuple(decisions[index] for index in sorted(decisions)))


def select_titles(predictions: Sequence[Element], scopes: Sequence[DisplayScope],
                  *, exclusions: Sequence[Box] = (), retain_unassigned: bool = False) -> TitleSelection:
    """Select one scored native title per verified scope before recognition."""
    contours = {scope.display_id: np.asarray(scope.polygon, dtype=np.float32) for scope in scopes}
    if len(contours) != len(scopes):
        raise ValueError("Display scope IDs must be unique")

    decisions: dict[int, TitleDecision] = {}
    ranked: dict[str, list[tuple[float, Box, int]]] = {}
    for index, element in enumerate(predictions):
        if element.native_class != "title":
            continue
        if any(_overlaps(element.box, exclusion) for exclusion in exclusions):
            decisions[index] = TitleDecision(index, "excluded_overlay")
            continue
        if not contours:
            decisions[index] = TitleDecision(index, "no_display_scope")
            continue

        polygon = _box_polygon(element.box)
        area = cv2.contourArea(polygon)
        intersections = {display_id: cv2.intersectConvexConvex(polygon, contour)[0]
                         for display_id, contour in contours.items()}
        matches = tuple(sorted(display_id for display_id, overlap in intersections.items()
                               if area > 0 and overlap >= TITLE_DISPLAY_COVERAGE * area))
        if len(matches) != 1:
            if matches:
                status = "ambiguous_scope"
            elif any(overlap > 0 for overlap in intersections.values()):
                status = "unassigned_scope"
            else:
                status = "outside_display"
            decisions[index] = TitleDecision(index, status, matching_displays=matches)
            continue

        display_id, = matches
        score = element.detection_confidence
        if score is None or not math.isfinite(score):
            decisions[index] = TitleDecision(index, "invalid_confidence", display_id, matches)
            continue
        ranked.setdefault(display_id, []).append((-score, element.box, index))

    selected = {}
    for display_id, candidates in ranked.items():
        _, _, winner = min(candidates)  # equal scores prefer the lexicographically first native box
        for _, _, index in candidates:
            status = "selected" if index == winner else "duplicate_title"
            decisions[index] = TitleDecision(index, status, display_id, (display_id,))
        selected[winner] = replace(predictions[winner], display_id=display_id)

    if retain_unassigned:
        indices = [index for index, decision in decisions.items()
                   if decision.status in {"no_display_scope", "ambiguous_scope", "unassigned_scope", "outside_display"}]
        fallback = select_unassigned_titles([predictions[index] for index in indices])
        for item in fallback.decisions:
            index = indices[item.prediction_index]
            if item.status == "selected":
                selected[index] = replace(predictions[index], display_id=None)
            if item.status != "selected" or decisions[index].status != "ambiguous_scope":
                decisions[index] = replace(item, prediction_index=index)

    elements = tuple(selected.get(index, element) for index, element in enumerate(predictions)
                     if index not in decisions or index in selected)
    return TitleSelection(elements, tuple(decisions[index] for index in sorted(decisions)))


@dataclass(frozen=True)
class TextRegion:
    box: Box
    raw_text: str
    confidence: float | None
    role: str | None = None
    display_id: str | None = None
    region: str | None = None


class Detector(Protocol):
    def detect(self, frame: np.ndarray) -> list[Element]: ...
    def close(self) -> None: ...


class OCR(Protocol):
    def read(self, frame: np.ndarray) -> list[TextRegion]: ...
    def close(self) -> None: ...


def _covers(box: Box, text_box: Box) -> bool:
    l, t, r, b = text_box
    if r <= l or b <= t:
        return False
    overlap = max(0, min(r, box[2]) - max(l, box[0])) * max(0, min(b, box[3]) - max(t, box[1]))
    return overlap >= 0.8 * (r - l) * (b - t)


def associate(controls: list[Element], regions: list[TextRegion]) -> list[Element]:
    """Keep unmatched/ambiguous text and associate only uniquely covered boxes."""
    output = controls.copy()
    assigned = [[] for _ in controls]
    for word in regions:
        matches = [i for i, control in enumerate(controls)
                   if (word.role != "title" and _covers(control.box, word.box)
                       and (word.display_id is None or control.display_id in (None, word.display_id)))]
        if len(matches) == 1:
            assigned[matches[0]].append(word)
        else:
            kind = "title" if word.role == "title" else "text"
            output.append(Element(word.box, None, kind, raw_text=word.raw_text,
                                  ocr_confidence=word.confidence, display_id=word.display_id,
                                  region=word.region))
    for i, words in enumerate(assigned):
        if words:
            words.sort(key=lambda word: (word.box[1], word.box[0]))
            scores = [word.confidence for word in words if word.confidence is not None]
            text = " ".join(word.raw_text for word in words)
            element = output[i]
            output[i] = replace(element, raw_text=text, ocr_confidence=min(scores, default=None),
                                value=normalize(text) if element.kind == "field" else None)
    return output
