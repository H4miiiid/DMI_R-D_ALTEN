"""Crop-only text and icon recognition for V3 detector observations."""

from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from time import perf_counter
from typing import Iterator, Protocol, Sequence
import math
import re
from threading import Event

import cv2
import numpy as np

from ..shared.detection.icons import ASSET_DIRECTORY, V3_NAVIGATION_ICONS, _asset_mask, _foreground, _normalize
from ..shared.mode_observation import _mask
from .observations import DisplayScope, Element, TextRegion, normalize

TEXT_MINIMUM = {"title": 0.60, "button": 0.65, "input field": 0.65}
ICON_MINIMUM = 0.77
ICON_MARGIN = 0.06
TRIANGLE_ARROW_MINIMUM = 0.72
ICON_COLORS = ("neutral", "yellow", "red")
UNFAMILIAR_BOX_DISPLAY_FRACTION = 0.25
DRIVER_ID_TITLE = re.compile(r"driver\s*id", re.IGNORECASE)
KEYPAD_LABEL = re.compile(r"([0-9])(?:\s*[A-Za-z]{1,6})?")


class CropOCR(Protocol):
    def read_crops(self, crops: list[np.ndarray], *, multiline: list[bool], deadline: float | None = None,
                   stop: Event | None = None) -> list[list[TextRegion]]: ...
    def close(self) -> None: ...


@dataclass(frozen=True)
class IconEvidence:
    color: str
    candidate: str
    score: float
    runner_up: str | None
    margin: float


@dataclass(frozen=True, eq=False)
class IconGlyph:
    color: str
    aspect: float
    mask: np.ndarray
    vector: np.ndarray


@dataclass(frozen=True, eq=False)
class UnfamiliarIcon:
    color: str
    vector: np.ndarray
    image: np.ndarray
    box_px: tuple[int, int, int, int]


@dataclass(frozen=True)
class Reading:
    element: Element
    crop_px: tuple[int, int, int, int] | None
    name: str | None
    values: str | None
    decision: str
    ocr: tuple[TextRegion, ...] = ()
    icons: tuple[IconEvidence, ...] = ()


@dataclass(frozen=True)
class RecognitionFrame:
    readings: tuple[Reading, ...]
    prepare_ms: float
    ocr_ms: float
    templates_ms: float
    unfamiliar: dict[Element, UnfamiliarIcon] = field(default_factory=dict)


def _native_crop(frame: np.ndarray, element: Element) -> tuple[np.ndarray, tuple[int, int, int, int]]:
    height, width = frame.shape[:2]
    left, top, right, bottom = element.box
    x1, y1 = max(0, math.floor(left)), max(0, math.floor(top))
    x2, y2 = min(width, math.ceil(right)), min(height, math.ceil(bottom))
    return frame[y1:max(y1, y2), x1:max(x1, x2)], (x1, y1, x2, y2)


def _inset(image: np.ndarray, margin: float) -> np.ndarray:
    height, width = image.shape[:2]
    dx, dy = min(6, round(width * margin)), min(6, round(height * margin))
    return image[dy:height - dy, dx:width - dx]


def _prepare_text(crop: np.ndarray, kind: str) -> np.ndarray | None:
    if min(crop.shape[:2]) < 6:
        return None
    if kind == "title":
        # Keep glyphs at the detector edge and trim blank header space before line OCR.
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        if np.median(gray) < 100:
            gray = cv2.bitwise_not(gray)
        _, ink = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
        height, width = ink.shape
        _, labels, stats, _ = cv2.connectedComponentsWithStats(ink)
        keep = [index for index, (_, _, w, h, area) in enumerate(stats[1:], 1)
                if area >= 3 and w < width * 0.90 and h < height * 0.97]
        if keep:
            x, y, w, h = cv2.boundingRect(np.isin(labels, keep).astype(np.uint8))
            gray = gray[y:y + h, x:x + w]
        height, width = gray.shape
        scale = min(1.0 if keep else 1.65, 1536 / width, 192 / height)
        if scale != 1.0:
            gray = cv2.resize(gray, (max(1, round(width * scale)), max(1, round(height * scale))),
                              interpolation=cv2.INTER_LINEAR)
        return cv2.copyMakeBorder(gray, 12, 12, 12, 12, cv2.BORDER_CONSTANT, value=255)
    wide_field = kind == "input field" and crop.shape[1] >= 3 * crop.shape[0]
    if wide_field:
        margin = round(crop.shape[0] * 0.20)
        crop = crop[margin:crop.shape[0] - margin]
    gray = cv2.cvtColor(_inset(crop, 0.035), cv2.COLOR_BGR2GRAY)
    background = float(np.median(gray))
    if background >= 100:
        gray = cv2.bitwise_not(gray)
        background = 255 - background
    if kind == "input field":
        # Remove illumination gradients from pale fields while retaining local strokes.
        gray = cv2.morphologyEx(gray, cv2.MORPH_TOPHAT,
                                cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (15, 15)))
        background = float(np.median(gray))
    highlight = float(np.percentile(gray, 99.8))
    if highlight - background < (8 if kind == "input field" else 14):
        return None
    threshold, _ = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    ink = cv2.threshold(gray, max(threshold, background + (highlight - background) * 0.40),
                        255, cv2.THRESH_BINARY)[1]

    height, width = ink.shape
    _, labels, stats, _ = cv2.connectedComponentsWithStats(ink)
    keep = [index for index, (x, y, w, h, area) in enumerate(stats[1:], 1)
            if area >= 3 and w < width * 0.90 and h < height * 0.95
            and not (wide_field and width - (x + w) <= 12 and h >= 3 * w)]
    if not keep:
        return None
    ink = np.isin(labels, keep).astype(np.uint8) * 255
    x, y, width, height = cv2.boundingRect(ink)
    glyphs = cv2.bitwise_not(ink[y:y + height, x:x + width])
    scale = min(768 / width, 160 / height, max(1.0, 31 / height), 3.0)
    scaled = cv2.resize(glyphs, (max(1, round(width * scale)), max(1, round(height * scale))),
                        interpolation=cv2.INTER_CUBIC)
    return cv2.copyMakeBorder(scaled, 12, 12, 12, 12, cv2.BORDER_CONSTANT, value=255)


def _aspect(mask: np.ndarray) -> float:
    _, _, width, height = cv2.boundingRect(mask)
    return width / height


def _solid_triangle(prepared: np.ndarray) -> bool:
    contours, _ = cv2.findContours(cv2.threshold(prepared, 128, 255, cv2.THRESH_BINARY_INV)[1],
                                   cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    contours = [contour for contour in contours if cv2.contourArea(contour) >= 5]
    if len(contours) != 1:
        return False
    contour, = contours
    return len(cv2.approxPolyDP(contour, 0.045 * cv2.arcLength(contour, True), True)) == 3


def icon_assets(root: Path = ASSET_DIRECTORY) -> tuple[Path, ...]:
    # Keep the qualified V3 inventory and labels when the shared assets have
    # been moved into the per-monitor layout.
    if not (root / "settings.bmp").is_file() and (root / "sense/white_labels/settings.bmp").is_file():
        white = root / "sense/white_labels"
        yellow = root / "sense/yellow_labels"
        return tuple([white / f"level_{n}.bmp" for n in range(3)]
                     + [white / f"MO_{n:02}.bmp" for n in (1, 6, 7, 9, 14, 16, 19, 21)]
                     + [yellow / f"MO_{n:02}.bmp" for n in (2, 5, 8, 10, 15, 17, 20, 22)]
                     + [white / "power.bmp", white / "settings.bmp"]
                     + [white / f"{name}.bmp" for name in sorted(V3_NAVIGATION_ICONS)])
    assets = sorted(root.glob("levels/*.bmp")) + sorted(root.glob("modes/*/*.bmp"))
    assets += [root / "modes/power.bmp", root / "settings.bmp"]
    assets.extend(path for path in sorted(root.glob("*.bmp")) if path.stem in V3_NAVIGATION_ICONS)
    return tuple(assets)


def icon_id(path: Path) -> str:
    if path.parent.name == "white_labels" and path.stem in ("level_0", "level_1", "level_2"):
        return f"level{path.stem[-1]}_icon"
    return path.stem


def enrolled_glyph(image, color):
    glyph = _clear_glyph(tuple(_glyphs(image, include_red=True))) if image is not None else None
    return glyph if glyph is not None and glyph.color == color else None


def _glyphs(crop: np.ndarray, *, include_red: bool) -> Iterator[IconGlyph]:
    if min(crop.shape[:2]) < 8:
        return
    image = _inset(crop, 0.045)
    neutral = _foreground(image)
    masks = [("neutral", neutral), ("yellow", _mask(image, True))]
    if include_red:
        hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
        red = cv2.inRange(hsv, (0, 100, 80), (10, 255, 255))
        red |= cv2.inRange(hsv, (170, 100, 80), (179, 255, 255))
        neutral[red != 0] = 0
        masks.append(("red", red))
    for color, mask in masks:
        _, _, width, height = cv2.boundingRect(mask)
        area = cv2.countNonZero(mask)
        # Ignore specks, solid fills and bright edges spanning a box.
        if (min(width, height) >= 7 and 20 <= area <= 0.88 * width * height
                and width < 0.98 * image.shape[1]):
            yield IconGlyph(color, width / height, mask, _normalize(mask))


def _clear_glyph(glyphs: tuple[IconGlyph, ...]) -> IconGlyph | None:
    if len(glyphs) == 1:
        return glyphs[0]
    if tuple(glyph.color for glyph in glyphs) != ("neutral", "red"):
        return None
    neutral, red = glyphs
    x1, y1, w1, h1 = cv2.boundingRect(neutral.mask)
    x2, y2, w2, h2 = cv2.boundingRect(red.mask)
    width = max(0, min(x1 + w1, x2 + w2) - max(x1, x2))
    height = max(0, min(y1 + h1, y2 + h2) - max(y1, y2))
    # Red status icons can use a contrasting white foreground or background.
    if width * height >= 0.75 * min(w1 * h1, w2 * h2):
        return red
    return None


def _variants(mask: np.ndarray) -> np.ndarray:
    return np.array([_normalize(cv2.dilate(mask, np.ones((size, size), np.uint8))) for size in (1, 2, 3)])


class IconMatcher:
    """Match native crop silhouettes against the V3 inventory by filename stem."""

    def __init__(self, root: Path = ASSET_DIRECTORY, *, enrollment_directory: Path | None = None):
        assets = self.assets = icon_assets(root)
        self.templates = {color: [] for color in ICON_COLORS}
        self.enrolled = {color: [] for color in ICON_COLORS}
        self.enrollment_errors: list[dict[str, str]] = []
        built_in_ids = {icon_id(path).casefold() for path in assets}
        if len(built_in_ids) != len(assets):
            raise ValueError("V3 icon template stems must be unique")
        for path in assets:
            color = "yellow" if path.parent.name in {"box_16", "yellow_labels"} else "neutral"
            if color == "yellow":
                image = cv2.imread(str(path))
                if image is None:
                    raise ValueError(f"Missing V3 icon asset: {path}")
                mask = _mask(image, True)
            else:
                mask = _asset_mask(path)
            if not mask.any():
                raise ValueError(f"Empty V3 icon asset: {path}")
            self.templates[color].append((icon_id(path), _aspect(mask), _variants(mask)))
        if enrollment_directory is not None:
            self._load_enrolled(enrollment_directory, built_in_ids)

    def _load_enrolled(self, directory: Path, built_in_ids: set[str]) -> None:
        candidates = [path for color in ICON_COLORS for path in sorted((directory / color).glob("*.png"))]
        self._load_enrolled_paths(candidates, built_in_ids)

    def with_approved(self, paths):
        matcher = object.__new__(type(self))
        matcher.assets = self.assets
        matcher.templates = self.templates
        matcher.enrolled = {color: [] for color in ICON_COLORS}
        matcher.enrollment_errors = []
        matcher._load_enrolled_paths(paths, {icon_id(path).casefold() for path in self.assets})
        return matcher

    def _load_enrolled_paths(self, paths, built_in_ids):
        counts = Counter(path.stem.casefold() for path in paths)
        for path in paths:
            color, label = path.parent.name, path.stem
            if label.casefold() in built_in_ids or counts[label.casefold()] > 1:
                self.enrollment_errors.append({"path": str(path), "reason": "duplicate_id"})
                continue
            try:
                image = cv2.imread(str(path))
            except cv2.error:
                image = None
            if image is None:
                self.enrollment_errors.append({"path": str(path), "reason": "unreadable_image"})
                continue
            glyph = enrolled_glyph(image, color)
            if glyph is None:
                self.enrollment_errors.append({"path": str(path), "reason": "ambiguous_or_incorrect_color"})
                continue
            self.enrolled[color].append((label, glyph.aspect, _variants(glyph.mask)))

    def match(self, crop: np.ndarray, *, kind: str = "button") -> tuple[IconEvidence, ...]:
        return self.inspect(crop, kind=kind)[0]

    def inspect(self, crop: np.ndarray, *, kind: str) -> tuple[tuple[IconEvidence, ...], IconGlyph | None]:
        glyphs = tuple(_glyphs(crop, include_red=kind == "box"))
        results = []
        for glyph in glyphs:
            color = glyph.color
            templates = self.templates[color]
            if kind == "box":
                templates = templates + self.enrolled[color]
            scores = sorted((float(np.max(variants @ glyph.vector)), name)
                            for name, ratio, variants in templates
                            if (kind == "button" or name not in V3_NAVIGATION_ICONS)
                            and 0.60 <= glyph.aspect / ratio <= 1.65)
            if scores:
                score, name = scores[-1]
                runner_score, runner = scores[-2] if len(scores) > 1 else (-1.0, None)
                results.append(IconEvidence(color, name, score, runner, score - runner_score))
        unfamiliar = _clear_glyph(glyphs) if kind == "box" and all(
            result.score < ICON_MINIMUM for result in results) else None
        return tuple(results), unfamiliar


def _resolve(kind: str, ocr: tuple[TextRegion, ...], icons: tuple[IconEvidence, ...],
             *, graphic_only: bool = False) -> tuple[str | None, str | None, str]:
    text = None
    if not graphic_only and ocr and all(line.confidence is not None and line.confidence >= TEXT_MINIMUM[kind]
                                        for line in ocr):
        text = normalize(" ".join(line.raw_text for line in ocr))
        if kind != "input field" and text and not any(character.isalnum() for character in text):
            text = None
    if kind == "title":
        return text, None, "text" if text else "unreadable"
    if kind == "input field":
        if text:
            # The blinking cursor is rendered after the value, sometimes read as *_ by OCR.
            text = re.sub(r"(?:\s*\*?\s*_)+$", "", text).rstrip() or None
        return None, text, "text" if text else "unreadable"

    matches = {match.candidate for match in icons if match.margin >= ICON_MARGIN
               and (match.score >= ICON_MINIMUM
                    or (graphic_only and match.candidate.startswith("arrow_")
                        and match.score >= TRIANGLE_ARROW_MINIMUM))}
    if len(matches) > 1:
        return None, None, "ambiguous_icon"
    if not matches:
        if kind == "button" and text:
            return text, None, "text"
        reason = "ambiguous_icon" if any(match.score >= ICON_MINIMUM for match in icons) else "unreadable"
        if graphic_only and reason == "unreadable":
            reason = "unsupported_graphic"
        return None, None, reason
    icon, = matches
    if kind == "box":
        return None, icon, "icon"
    if icon == "close" and text and text.casefold() == "x":
        return icon, None, "icon"
    if text:
        return None, None, "text_icon_conflict"
    return icon, None, "icon"


def _keypad_digits(elements: Sequence[Element], panel: np.ndarray) -> set[int]:
    """Identify numeric cells from an observed four-row keypad below the field."""
    panel_elements = [(index, item) for index, item in enumerate(elements)
                      if item.centre_px is not None and cv2.pointPolygonTest(panel, item.centre_px, False) >= 0]
    fields = [item for _, item in panel_elements if item.native_class == "input field"]
    if len(fields) != 1:
        return set()
    left, top, right, bottom = fields[0].box
    width, height = right - left, bottom - top
    keys = []
    for index, item in panel_elements:
        if item.native_class != "button":
            continue
        x1, y1, x2, y2 = item.box
        x, y = item.centre_px
        if (y > bottom and left < x < right and 0.20 * width <= x2 - x1 <= 0.43 * width
                and 0.55 * height <= y2 - y1 <= 1.65 * height):
            keys.append((y, int(3 * (x - left) / width), index))

    rows = []
    for key in sorted(keys):
        if not rows or key[0] - rows[-1][0][0] > 0.55 * height:
            rows.append([])
        rows[-1].append(key)
    if len(rows) < 4 or any(len({column for _, column, _ in row}) < 2 for row in rows[:3]):
        return set()
    pitch = np.diff([float(np.median([y for y, _, _ in row])) for row in rows[:4]])
    step = float(np.median(pitch[:2]))
    if not np.all((pitch >= 0.60 * step) & (pitch <= 1.50 * step)):
        return set()
    return {index for row in rows[:3] for _, _, index in row} | {
        index for _, column, index in rows[3] if column == 1
    }


class CropRecognizer:
    def __init__(self, ocr: CropOCR, icons: IconMatcher):
        self.ocr = ocr
        self.icons = icons

    def recognize(self, frame: np.ndarray, elements: Sequence[Element], *,
                  scopes: Sequence[DisplayScope] = (), deadline: float | None = None,
                  stop: Event | None = None, allow_unassigned_titles: bool = False) -> RecognitionFrame:
        """Recognize supplied observations after title arbitration."""
        started = perf_counter()
        crops = []
        pages = []
        graphics = set()
        for index, element in enumerate(elements):
            kind = element.native_class
            if kind not in {"title", "button", "input field", "box"}:
                raise ValueError(f"Unexpected V3 class: {kind}")
            if kind == "title" and element.display_id is None and not allow_unassigned_titles:
                raise ValueError("Only selected titles can enter crop recognition")
            crop, bounds = _native_crop(frame, element)
            crops.append((crop, bounds))
            if kind in TEXT_MINIMUM and (prepared := _prepare_text(crop, kind)) is not None:
                pages.append((index, prepared, kind == "button"))
                if kind == "button" and _solid_triangle(prepared):
                    graphics.add(index)
        prepared_at = perf_counter()
        limits = {} if deadline is None and stop is None else {"deadline": deadline, "stop": stop}
        regions = self.ocr.read_crops([page for _, page, _ in pages],
                                      multiline=[multiline for _, _, multiline in pages], **limits) if pages else []
        text = {index: tuple(lines) for (index, _, _), lines in zip(pages, regions, strict=True)}
        recognized_at = perf_counter()
        driver_displays = set()
        driver_candidates = set()
        for index, element in enumerate(elements):
            if element.native_class == "title":
                name, _, _ = _resolve("title", text.get(index, ()), ())
                if name and DRIVER_ID_TITLE.fullmatch(name):
                    driver_displays.add(element.display_id)
                elif name and re.fullmatch(r"driver\s*d", name, re.IGNORECASE):
                    # OCR occasionally drops the narrow I. Require a measured keypad in this case.
                    driver_candidates.add(element.display_id)
        contours = {scope.display_id: np.asarray(scope.polygon, dtype=np.float32) for scope in scopes}
        display_sizes = {display: cv2.boundingRect(contour)[2:] for display, contour in contours.items()}
        numeric_keys = set().union(*(_keypad_digits(elements, contours[display])
                                     for display in driver_displays | driver_candidates if display in contours))
        readings = []
        unfamiliar = {}
        for index, (element, (crop, bounds)) in enumerate(zip(elements, crops, strict=True)):
            kind = element.native_class
            ocr = text.get(index, ())
            icons, glyph = self.icons.inspect(crop, kind=kind) if kind in {"button", "box"} else ((), None)
            name, values, decision = _resolve(kind, ocr, icons, graphic_only=index in graphics)
            display_size = display_sizes.get(element.display_id)
            # YOLO also labels large widgets such as the speedometer as boxes.
            if glyph is not None and display_size is not None and all(
                    size <= span * UNFAMILIAR_BOX_DISPLAY_FRACTION
                    for size, span in zip(crop.shape[1::-1], display_size, strict=True)):
                unfamiliar[element] = UnfamiliarIcon(glyph.color, glyph.vector, crop.copy(), bounds)
                decision = "unfamiliar_icon"
            if index in numeric_keys and name:
                if decision == "text" and name[0] in "0123456789":
                    name, decision = name[0], "keypad_digit"
                else:
                    name, decision = None, "unreadable_keypad_digit"
            elif driver_displays and kind == "button" and decision == "text" and name:
                digit = KEYPAD_LABEL.fullmatch(name)
                if digit:
                    panels = [display for display, contour in contours.items()
                              if cv2.pointPolygonTest(contour, element.centre_px, False) >= 0]
                    if len(panels) == 1 and panels[0] in driver_displays:
                        name, decision = digit[1], "keypad_digit"
            readings.append(Reading(element, bounds, name, values, decision, ocr, icons))
        return RecognitionFrame(tuple(readings), (prepared_at - started) * 1000,
                                (recognized_at - prepared_at) * 1000, (perf_counter() - recognized_at) * 1000, unfamiliar)

    def close(self) -> None:
        self.ocr.close()
