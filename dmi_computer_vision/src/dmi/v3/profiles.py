"""Optional profile coverage checks applied after visual recognition."""

import json
from pathlib import Path
import re

from .observations import Element


def _label(value: str) -> str:
    return re.sub(r"[^\w]+", "_", value.casefold()).strip("_")


class ProfileChecklist:
    def __init__(self, path: Path):
        payload = json.loads(path.read_text())
        if payload["schema_version"] != 1:
            raise ValueError("Unsupported profile version")
        self.profiles = {screen["title"].casefold(): screen for screen in payload["screens"]}

    def coverage(self, title: Element | None, elements: list[Element]) -> tuple[bool, list, list] | None:
        if title is None or title.text is None:
            return None
        profile = self.profiles.get(title.text.casefold())
        if profile is None:
            return None
        missing, ambiguous = [], []
        if title.region != profile["title_side"]:
            missing.append(f"{profile['title_side']}/title")
        for side in ("left", "right"):
            for requirement in profile[side]["required"]:
                kind, _, label = requirement.partition("/")
                matches = [element for element in elements
                           if element.region == side and self._matches(element, kind, label)]
                key = f"{side}/{requirement}"
                if not matches:
                    missing.append(key)
                elif len(matches) > 1:
                    ambiguous.append(key)
        return not missing and not ambiguous, missing, ambiguous

    @staticmethod
    def _matches(element: Element, kind: str, label: str) -> bool:
        expected = {"buttons": "button", "boxes": "box", "data_field": "field"}.get(kind, kind)
        if element.kind != expected:
            return False
        if not label:
            return True
        if expected == "box":
            return element.semantic_id == label
        observed = element.semantic_id or _label(element.text or "")
        # The profile represents digit buttons by role. The OCR glyph remains verbatim.
        return observed == label or (label.startswith("digit_") and observed == label[6:])
