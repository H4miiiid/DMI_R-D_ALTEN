"""One annotated JPEG from the capture's existing frame owner."""

from dataclasses import dataclass

import cv2

from ..shared.detection.icons import V3_NAVIGATION_ICONS

COLORS = {"box": (210, 95, 230), "button": (25, 205, 255), "input field": (255, 245, 50),
          "title": (90, 255, 70)}


LABEL_FONT = cv2.FONT_HERSHEY_SIMPLEX


@dataclass(frozen=True)
class PreviewLabel:
    text: str
    box: tuple[int, int, int, int]
    anchor: tuple[int, int]
    origin: tuple[int, int]
    scale: float
    stroke: int
    color: tuple[int, int, int]
    navigation: bool


def _overlap(a, b):
    return max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(0, min(a[3], b[3]) - max(a[1], b[1]))


def place_labels(readings, frame_size):
    """Place readable badges near native boxes, giving navigation labels first choice."""
    frame_width, frame_height = frame_size
    scale_factor = max(0.45, min(1.25, frame_width / 2304))
    gap = max(4, round(10 * scale_factor))
    items = []
    protected = []
    for box, text, kind in readings:
        navigation = kind == "button" and text in V3_NAVIGATION_ICONS
        items.append((0 if navigation else 1 if kind == "button" else 2, box, text, kind))
        x1, y1, x2, y2 = box
        dx = round((x2 - x1) * 0.20) if kind == "button" else 0
        dy = round((y2 - y1) * 0.24)
        protected.append((x1 + dx, y1 + dy, x2 - dx, y2 - dy))

    placed = []
    # Preserve the source HUD region and the existing legend at the top of the preview.
    occupied = [(0, 0, frame_width, 46)] if frame_height > 140 else []
    for priority, (x1, y1, x2, y2), text, kind in sorted(items):
        navigation = priority == 0
        label = text.encode("ascii", "replace").decode()
        scale = scale_factor * (1.40 if navigation else 0.94)
        stroke = max(1, round(scale_factor * (3 if navigation else 2)))
        padding = max(3, round(scale_factor * (9 if navigation else 6)))
        (word_width, word_height), baseline = cv2.getTextSize(label, LABEL_FONT, scale, stroke)
        if word_width + 2 * padding > frame_width - 4:
            scale *= (frame_width - 4 - 2 * padding) / word_width
            (word_width, word_height), baseline = cv2.getTextSize(label, LABEL_FONT, scale, stroke)
        width, height = word_width + 2 * padding, word_height + baseline + 2 * padding
        cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
        below = (cx - width // 2, y2 + gap, (cx, y2))
        above = (cx - width // 2, y1 - height - gap, (cx, y1))
        left = (x1 - width - gap, cy - height // 2, (x1, cy))
        right = (x2 + gap, cy - height // 2, (x2, cy))
        candidates = (left, below, right, above) if navigation and text in {"arrow_up", "arrow_down"} else (
            below, above, left, right)
        if priority == 1 and width + 2 * gap <= x2 - x1 and height + 2 * gap <= y2 - y1:
            candidates = ((x1 + gap, y1 + gap, (x1, y1)), *candidates)

        options = []
        for index, (x, y, anchor) in enumerate(candidates):
            x = max(2, min(x, frame_width - width - 2))
            y = max(2, min(y, frame_height - height - 2))
            box = (x, y, x + width, y + height)
            options.append((sum(_overlap(box, other) for other in occupied),
                            sum(_overlap(box, core) for core in protected), index, box, anchor))
        _, _, _, box, anchor = min(options)
        x, y, _, _ = box
        color = COLORS[kind]
        placed.append(PreviewLabel(label, box, anchor, (x + padding, y + padding + word_height),
                                   scale, stroke, color, navigation))
        occupied.append((box[0] - 3, box[1] - 3, box[2] + 3, box[3] + 3))
    return placed


def draw_labels(image, labels):
    for label in labels:
        left, top, right, bottom = label.box
        x, y = label.anchor
        end = (max(left, min(right, x)), max(top, min(bottom, y)))
        cv2.line(image, label.anchor, end, label.color, 2 if label.navigation else 1, cv2.LINE_AA)
    for label in reversed(labels):
        left, top, right, bottom = label.box
        cv2.rectangle(image, (left, top), (right, bottom), (15, 17, 21), -1)
        cv2.rectangle(image, (left, top), (right, bottom), label.color, 2 if label.navigation else 1)
        cv2.putText(image, label.text, label.origin, LABEL_FONT, label.scale, (250, 250, 250),
                    label.stroke, cv2.LINE_AA)

def snapshot_preview(frame, elements):
    height, width = frame.shape[:2]
    scale = min(1.0, 1280 / width)
    size = round(width * scale), max(1, round(height * scale))
    image = cv2.resize(frame, size, interpolation=cv2.INTER_AREA) if scale < 1 else frame.copy()
    readings = []
    for element in elements:
        color = COLORS[element["class"]]
        x1, y1, x2, y2 = (round(value * scale) for value in element["box_px"])
        cv2.rectangle(image, (x1, y1), (x2, y2), color, 1)
        if "centre_px" in element:
            cv2.circle(image, tuple(round(value * scale) for value in element["centre_px"]), 2, color, -1)
        label = element["name"] or element["values"]
        if label:
            readings.append(((x1, y1, x2, y2), label, element["class"]))
    draw_labels(image, place_labels(readings, size))
    ok, jpeg = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 83])
    return (jpeg.tobytes(), *size) if ok else None


def jpeg_at_width(picture, max_width):
    if picture is None or not max_width or picture[1] <= max_width:
        return picture
    import numpy as np

    jpeg, width, height = picture
    frame = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
    if frame is None:
        return None
    size = max_width, max(1, round(height * max_width / width))
    image = cv2.resize(frame, size, interpolation=cv2.INTER_AREA)
    ok, encoded = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 83])
    return (encoded.tobytes(), *size) if ok else None


def thumbnail(path):
    frame = cv2.imread(str(path))
    if frame is None:
        return None
    ok, image = cv2.imencode(".png", frame)
    return image.tobytes() if ok and image.nbytes <= 64 * 1024 else None
