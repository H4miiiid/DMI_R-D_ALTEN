"""Crop-only text and icon recognition for V3 detector observations."""

from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from typing import Protocol, Sequence
import math
import re

import cv2
import numpy as np

from ..shared.detection.icons import ASSET_DIRECTORY, V3_NAVIGATION_ICONS, _asset_mask, _foreground, _normalize
from ..shared.mode_observation import _mask
from .observations import DisplayScope, Element, TextRegion, normalize

TEXT_MINIMUM = {"title": 0.60, "button": 0.65, "input field": 0.65}
ICON_MINIMUM = 0.77
ICON_MARGIN = 0.06
TRIANGLE_ARROW_MINIMUM = 0.72
DRIVER_ID_TITLE = re.compile(r"driver\s*id", re.IGNORECASE)
KEYPAD_LABEL = re.compile(r"([0-9])(?:\s*[A-Za-z]{1,6})?")


class CropOCR(Protocol):
    def read_crops(self, crops: list[np.ndarray], *, multiline: list[bool]) -> list[list[TextRegion]]: ...
    def close(self) -> None: ...


@dataclass(frozen=True)
class IconEvidence:
    color: str
    candidate: str
    score: float
    runner_up: str | None
    margin: float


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


class IconMatcher:
    """Match native crop silhouettes against the V3 inventory by filename stem."""

    def __init__(self, root: Path = ASSET_DIRECTORY):
        assets = sorted(root.glob("levels/*.bmp")) + sorted(root.glob("modes/*/*.bmp"))
        assets += [root / "modes/power.bmp", root / "settings.bmp"]
        assets.extend(path for path in sorted(root.glob("*.bmp")) if path.stem in V3_NAVIGATION_ICONS)
        self.assets = tuple(assets)
        self.templates = {"neutral": [], "yellow": []}
        if len({path.stem for path in assets}) != len(assets):
            raise ValueError("V3 icon template stems must be unique")
        for path in assets:
            color = "yellow" if path.parent.name == "box_16" else "neutral"
            if color == "yellow":
                image = cv2.imread(str(path))
                if image is None:
                    raise ValueError(f"Missing V3 icon asset: {path}")
                mask = _mask(image, True)
            else:
                mask = _asset_mask(path)
            if not mask.any():
                raise ValueError(f"Empty V3 icon asset: {path}")
            variants = np.array([_normalize(cv2.dilate(mask, np.ones((size, size), np.uint8)))
                                 for size in (1, 2, 3)])
            self.templates[color].append((path.stem, _aspect(mask), variants))

    def match(self, crop: np.ndarray, *, kind: str = "button") -> tuple[IconEvidence, ...]:
        if min(crop.shape[:2]) < 8:
            return ()
        image = _inset(crop, 0.045)
        results = []
        for color, mask in (("neutral", _foreground(image)), ("yellow", _mask(image, True))):
            x, y, width, height = cv2.boundingRect(mask)
            if min(width, height) < 7:
                continue
            # Ignore a solid fill or a bright edge extending across the entire crop.
            area = cv2.countNonZero(mask)
            if area < 20 or area > 0.88 * width * height or width >= 0.98 * image.shape[1]:
                continue
            vector = _normalize(mask)
            aspect = width / height
            scores = sorted((float(np.max(variants @ vector)), name)
                            for name, ratio, variants in self.templates[color]
                            if (kind == "button" or name not in V3_NAVIGATION_ICONS)
                            and 0.60 <= aspect / ratio <= 1.65)
            if scores:
                score, name = scores[-1]
                runner_score, runner = scores[-2] if len(scores) > 1 else (-1.0, None)
                results.append(IconEvidence(color, name, score, runner, score - runner_score))
        return tuple(results)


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
                  scopes: Sequence[DisplayScope] = ()) -> RecognitionFrame:
        """Recognize supplied observations after title arbitration."""
        started = perf_counter()
        crops = []
        pages = []
        graphics = set()
        for index, element in enumerate(elements):
            kind = element.native_class
            if kind not in {"title", "button", "input field", "box"}:
                raise ValueError(f"Unexpected V3 class: {kind}")
            if kind == "title" and element.display_id is None:
                raise ValueError("Only selected titles can enter crop recognition")
            crop, bounds = _native_crop(frame, element)
            crops.append((crop, bounds))
            if kind in TEXT_MINIMUM and (prepared := _prepare_text(crop, kind)) is not None:
                pages.append((index, prepared, kind == "button"))
                if kind == "button" and _solid_triangle(prepared):
                    graphics.add(index)
        prepared_at = perf_counter()
        regions = self.ocr.read_crops([page for _, page, _ in pages],
                                      multiline=[multiline for _, _, multiline in pages]) if pages else []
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
        numeric_keys = set().union(*(_keypad_digits(elements, contours[display])
                                     for display in driver_displays | driver_candidates if display in contours))
        readings = []
        for index, (element, (crop, bounds)) in enumerate(zip(elements, crops, strict=True)):
            kind = element.native_class
            ocr = text.get(index, ())
            icons = self.icons.match(crop, kind=kind) if kind in {"button", "box"} else ()
            name, values, decision = _resolve(kind, ocr, icons, graphic_only=index in graphics)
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
                                (recognized_at - prepared_at) * 1000, (perf_counter() - recognized_at) * 1000)

    def close(self) -> None:
        self.ocr.close()
