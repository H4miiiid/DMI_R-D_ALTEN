"""Read V3 verification inputs from a single saved snapshot."""

import unicodedata

from dmi_vision_v3 import icon_assets, icon_id

ICON_NAMES = frozenset(icon_id(path) for path in icon_assets() if path.is_file())


def normalize(text):
    return " ".join("".join(c for c in unicodedata.normalize("NFKD", text)
                            if not unicodedata.combining(c)).casefold().split())


class Saved:
    def __init__(self, snapshot, enrolled_icons=()):
        self.rows = snapshot["elements"]
        if snapshot.get("schema_version") == 4:
            profile = snapshot.get("monitor_profile") or {}
            primary = profile.get("primary_display_id")
            displays = snapshot.get("display_calibrations", {})
            if primary is None and len(displays) == 1:
                primary = next(iter(displays))
        else:
            primary = "sense" if snapshot["monitor_type"] == "SENSE" else "twins_right"
        self.unresolved_primary = primary is None
        self.screen = next((row["name"] for row in self.rows if primary is not None
                            and row["class"] == "title" and row["display_id"] == primary and row["name"]), "")
        self.texts = tuple(value for row in self.rows if (value := self._text(row)))
        icon_names = ICON_NAMES.union(enrolled_icons)
        self.icons = {value for row in self.rows
                      if (value := row["values"] if row["class"] == "box"
                          else row["name"] if row["class"] == "button" else None) in icon_names}

    @staticmethod
    def _text(row):
        kind = row["class"]
        if kind == "input field":
            return row["values"]
        if kind == "title" or (kind == "button" and row["name"] not in ICON_NAMES):
            return row["name"]
        return None
