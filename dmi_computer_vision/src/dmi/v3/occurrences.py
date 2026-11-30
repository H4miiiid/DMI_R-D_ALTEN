"""Screen occurrence segmentation and observation-only snapshot export."""

from collections import Counter
from dataclasses import dataclass
import math
import re

from .locking import CENTER_TOLERANCE, OccurrenceLock
from .observations import Element, center
from .profiles import ProfileChecklist


@dataclass(frozen=True)
class Frame:
    index: int
    video_time: float
    timestamp: float
    elements: list[Element]

    def location(self) -> dict:
        return {"frame": self.index, "video_time": self.video_time, "timestamp": self.timestamp}


def _title(elements: list[Element]) -> Element | None:
    titles = [element for element in elements if element.kind == "title" and element.text]
    return titles[0] if len(titles) == 1 else None


def _changed(old: list[Element], current: list[Element]) -> tuple:
    title, observed_title = _title(old), _title(current)
    if title is not None:
        if observed_title is None:
            return ("missing_title",)
        if title.text.casefold() != observed_title.text.casefold():
            return ("title", observed_title.text.casefold())
    changes = []
    for index, element in enumerate(old):
        matches = [new for new in current if new.kind == element.kind
                   and new.native_class == element.native_class
                   and new.region == element.region and new.parent_id == element.parent_id
                   and new.display_id == element.display_id
                   and (element.kind != "text" or new.text == element.text)
                   and all(abs(a - b) <= CENTER_TOLERANCE
                           for a, b in zip(center(new.box), center(element.box)))]
        if len(matches) != 1:
            changes.append((index, "coverage", len(matches)))
            continue
        new = matches[0]
        if new.value is not None and element.value is not None and new.value != element.value:
            changes.append((index, "value", new.value))
        if new.enabled is not None and element.enabled is not None and new.enabled != element.enabled:
            changes.append((index, "activity", new.enabled))
        if (new.kind == "button" and new.text and element.text
                and new.text.casefold() != element.text.casefold()):
            changes.append((index, "label", new.text.casefold()))
    return tuple(changes)


class Occurrences:
    def __init__(self, checklist: ProfileChecklist | None = None):
        self.checklist = checklist
        self.visits = Counter()
        self._last_frame = -1
        self._last_timestamp = -1.0
        self._reset()

    def _reset(self) -> None:
        self.lock = OccurrenceLock()
        self.start = self.end = None
        self.pending = []
        self.change = ()

    def _accept(self, frame: Frame) -> None:
        if self.start is None:
            self.start = frame
        self.end = frame
        self.lock.update(frame.index, frame.timestamp, frame.elements)

    def update(self, frame: Frame) -> dict | None:
        if frame.index <= self._last_frame:
            return None
        if not math.isfinite(frame.timestamp) or frame.timestamp <= self._last_timestamp:
            raise ValueError("Occurrence frame timestamps must increase")
        self._last_frame, self._last_timestamp = frame.index, frame.timestamp
        # Preserve tentative boundary frames until the change is supported.
        change = _changed(self.lock.elements, frame.elements)
        if change:
            if change != self.change:
                self._discard_pending()
                self.change = change
            self.pending.append(frame)
            if len(self.pending) < 3:
                return None
            snapshot = self._snapshot()
            pending = self.pending
            self._reset()
            for sample in pending:
                self._accept(sample)
            return snapshot
        self._discard_pending()
        self._accept(frame)
        return None

    def _discard_pending(self) -> None:
        for frame in self.pending:
            self._accept(Frame(frame.index, frame.video_time, frame.timestamp, []))
        self.pending.clear()
        self.change = ()

    def finish(self) -> dict | None:
        self._discard_pending()
        snapshot = self._snapshot()
        self._reset()
        return snapshot

    def _snapshot(self) -> dict | None:
        if self.start is None:
            return None
        elements = self.lock.elements
        title = _title(elements)
        coverage = self.checklist.coverage(title, elements) if self.checklist else None
        complete, missing, ambiguous = coverage or (False, [], [])
        if sum(element.kind == "title" and bool(element.text) for element in elements) > 1:
            ambiguous.append("title")
        title_text = title.text if title else None
        stem = re.sub(r"[^A-Za-z0-9_-]+", "_", title_text or "Unknown").strip("_-")[:60]
        stem = stem or "Unknown"
        self.visits[stem.casefold()] += 1
        occurrence_id = f"{stem}_{self.visits[stem.casefold()]:03}"
        return {
            "occurrence_id": occurrence_id, "start": self.start.location(), "end": self.end.location(),
            "title": title_text, "raw_title": title.raw_text if title else None,
            "lock_state": ("COMPLETE_LOCK" if complete else "PARTIAL_LOCK" if elements else "ACQUIRING"),
            "completeness_basis": "profile" if coverage is not None else "unknown",
            "missing": missing, "ambiguous": ambiguous, "elements": self.lock.records(),
        }
