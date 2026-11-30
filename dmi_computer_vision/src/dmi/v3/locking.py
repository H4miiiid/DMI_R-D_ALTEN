"""Bounded occurrence-local confirmation in original camera pixels."""

from collections import deque
from dataclasses import asdict, dataclass, replace
from itertools import combinations
from statistics import median

from .observations import Element, center

WINDOW = 5
VOTES = 3
CENTER_TOLERANCE = 4.0


@dataclass(frozen=True)
class Sample:
    frame: int
    timestamp: float
    element: Element


def _identity(element: Element) -> tuple:
    label = element.text if element.kind in {"title", "text", "button"} else None
    return (element.kind, element.native_class, element.display_id, element.parent_id,
            element.region, element.semantic_id, label and label.casefold())


def _compatible(a: Element, b: Element, *, center_limit: float = CENTER_TOLERANCE) -> bool:
    return (
        _identity(a) == _identity(b)
        and all(abs(x - y) <= center_limit for x, y in zip(center(a.box), center(b.box)))
        and all(abs(x - y) <= 2 * center_limit for x, y in zip(a.box, b.box))
    )


def _median_geometry(samples: tuple[Sample, ...]) -> Element:
    box = tuple(median(edges) for edges in zip(*(sample.element.box for sample in samples)))
    base = samples[-1].element
    return replace(base, box=box, enabled=None, value=None, icon=None,
                   raw_text=None if base.kind == "field" else base.raw_text,
                   ocr_confidence=None if base.kind == "field" else base.ocr_confidence)


def _supports(samples: tuple[Sample, ...]) -> list[dict]:
    return [{"frame": sample.frame, "timestamp": sample.timestamp} for sample in samples]


class OccurrenceLock:
    def __init__(self) -> None:
        self._recent: deque[list[Sample]] = deque(maxlen=WINDOW)
        self._confirmed: list[tuple[Element, tuple[Sample, ...]]] = []
        self._content_support: dict[int, dict[str, tuple[Sample, ...]]] = {}
        self._last_frame = -1

    def update(self, frame: int, timestamp: float, elements: list[Element]) -> None:
        if frame <= self._last_frame:
            return
        self._last_frame = frame
        batch = [Sample(frame, timestamp, element) for element in elements]
        self._recent.append(batch)
        for current in batch:
            if sum(_compatible(current.element, item.element) for item in batch) != 1:
                continue
            existing = [index for index, (element, _) in enumerate(self._confirmed)
                        if _compatible(current.element, element)]
            if len(existing) > 1:
                continue
            candidates = []
            for prior in tuple(self._recent)[:-1]:
                matches = [sample for sample in prior if _compatible(
                    sample.element, current.element, center_limit=2 * CENTER_TOLERANCE)]
                if len(matches) == 1:
                    candidates.append(matches[0])
            index = existing[0] if existing else self._confirm_geometry(candidates, current)
            if index is not None:
                self._confirm_content(index, [*candidates, current])

    def _confirm_geometry(self, previous: list[Sample], current: Sample) -> int | None:
        for pair in combinations(reversed(previous), VOTES - 1):
            support = tuple(sorted((*pair, current), key=lambda sample: sample.frame))
            geometry = _median_geometry(support)
            if all(_compatible(geometry, sample.element) for sample in support):
                self._confirmed.append((geometry, support))
                return len(self._confirmed) - 1
        return None

    def _confirm_content(self, index: int, candidates: list[Sample]) -> None:
        element, geometry_support = self._confirmed[index]
        current = candidates[-1].element
        for key in ("value", "enabled", "icon"):
            value = getattr(current, key)
            if value is None or getattr(element, key) is not None:
                continue
            support = tuple(sample for sample in candidates if _compatible(element, sample.element)
                            and getattr(sample.element, key) == value)
            if len(support) < VOTES:
                continue
            element = replace(element, **{key: value})
            if key == "value":
                element = replace(element, raw_text=current.raw_text, ocr_confidence=current.ocr_confidence)
            self._content_support.setdefault(index, {})[key] = support[-VOTES:]
        self._confirmed[index] = element, geometry_support

    @property
    def elements(self) -> list[Element]:
        return [element for element, _ in self._confirmed]

    def records(self) -> list[dict]:
        return [
            {"element_id": f"element_{i + 1:04}", **asdict(element), "text": element.text,
             "center": center(element.box), "robot_xy": None, "supports": _supports(support),
             "content_supports": {key: _supports(samples)
                                  for key, samples in self._content_support.get(i, {}).items()}}
            for i, (element, support) in enumerate(self._confirmed)
        ]
