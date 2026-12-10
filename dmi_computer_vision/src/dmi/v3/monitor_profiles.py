"""Local monitor identities and versioned, normalized display layouts."""

import argparse
from contextlib import closing
from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
import sqlite3
import unicodedata

import cv2
import numpy as np

from .observations import DisplayScope

LEGACY_MONITORS = ("SENSE", "TWINS")
PROFILE_SCHEMA_VERSION = 1
DEFAULT_PROFILE_DATABASE = Path("monitor-profiles.sqlite3")


def monitor_name(value):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 128:
        raise ValueError("Provide a monitor name or ID of 1 to 128 characters")
    if any(unicodedata.category(char).startswith("C") for char in value):
        raise ValueError("Monitor names cannot contain control characters")
    return value.strip()


def _key(value):
    return unicodedata.normalize("NFKC", value).casefold()


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", value):
        raise ValueError("Profile and display IDs must use lowercase letters, digits, hyphens or underscores")
    return value


@dataclass(frozen=True)
class MonitorProfile:
    id: str
    name: str
    layout_revision: int
    displays: tuple[DisplayScope, ...]
    primary_display_id: str | None

    def native_scopes(self, width, height):
        if min(width, height) < 2:
            return ()
        return tuple(DisplayScope(scope.display_id, tuple((x * (width - 1), y * (height - 1))
                                                          for x, y in scope.polygon))
                     for scope in self.displays)


def _layout(displays, primary):
    scopes = []
    seen = set()
    for display in displays:
        display_id = _id(display["id"])
        if display_id in seen:
            raise ValueError("Display IDs must be unique within a profile")
        seen.add(display_id)
        points = tuple(tuple(point) for point in display["polygon"])
        if not 3 <= len(points) <= 16 or any(
            len(point) != 2 or any(type(value) not in (int, float)
                                  or not math.isfinite(value) or not 0 <= value <= 1 for value in point)
            for point in points
        ):
            raise ValueError("Display polygons require 3 to 16 normalized [x, y] points")
        contours = [np.asarray(scope.polygon, dtype=np.float32) for scope in scopes]
        contour = np.asarray(points, dtype=np.float32)
        scope = DisplayScope(display_id, points)
        if any(cv2.intersectConvexConvex(contour, other)[0] > 1e-6 for other in contours):
            raise ValueError("Registered display polygons cannot overlap")
        scopes.append(scope)
    if primary is not None and primary not in seen:
        raise ValueError("The primary display must belong to the profile")
    return tuple(scopes)


def _read(row):
    if row is None:
        return None
    profile_id, name, revision, layout, primary = row
    return MonitorProfile(profile_id, name, revision, _layout(json.loads(layout), primary), primary)


class MonitorProfiles:
    """Transactional profile edits and read-only capture-time lookups."""

    def __init__(self, path):
        self.path = Path(path)

    def identities(self):
        """List registered IDs and names for monitor selection."""
        if not self.path.exists():
            return ()
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.25)) as db:
            self._check_version(db)
            return tuple(db.execute("SELECT id, name FROM profiles ORDER BY name_key"))

    def lookup(self, identity):
        try:
            self.path.stat()
        except FileNotFoundError:
            return None
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)) as db:
            self._check_version(db)
            return _read(db.execute(
                "SELECT id, name, revision, layout, primary_display FROM profiles WHERE id = ? OR name_key = ?",
                (_key(identity), _key(identity)),
            ).fetchone())

    def save(self, profile_id, name, displays, primary_display_id=None, *, expected_revision=None):
        profile_id = _id(profile_id)
        name = monitor_name(name)
        identity = _key(name)
        if profile_id.upper() in LEGACY_MONITORS or identity.upper() in LEGACY_MONITORS:
            raise ValueError("SENSE and TWINS are reserved legacy monitor selectors")
        scopes = _layout(displays, primary_display_id)
        layout = json.dumps([{"id": scope.display_id, "polygon": scope.polygon} for scope in scopes],
                            allow_nan=False, separators=(",", ":"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("PRAGMA user_version").fetchone()[0] == 0:
                db.execute("CREATE TABLE profiles (id TEXT PRIMARY KEY, name TEXT NOT NULL, "
                           "name_key TEXT NOT NULL UNIQUE, revision INTEGER NOT NULL, "
                           "layout TEXT NOT NULL, primary_display TEXT)")
                db.execute(f"PRAGMA user_version = {PROFILE_SCHEMA_VERSION}")
            self._check_version(db)
            collision = db.execute(
                "SELECT id FROM profiles WHERE id <> ? AND (id = ? OR name_key IN (?, ?))",
                (profile_id, identity, identity, profile_id),
            ).fetchone()
            if collision:
                raise ValueError(f"Monitor name or ID already in use by {collision[0]}")
            old = db.execute("SELECT revision, layout FROM profiles WHERE id = ?", (profile_id,)).fetchone()
            if expected_revision is not None and expected_revision != (old[0] if old else 0):
                raise ValueError("The monitor layout changed. Reload the profile before saving.")
            revision = 1 if old is None else old[0] + (old[1] != layout)
            db.execute("INSERT INTO profiles VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
                       "name=excluded.name, name_key=excluded.name_key, revision=excluded.revision, "
                       "layout=excluded.layout, primary_display=excluded.primary_display",
                       (profile_id, name, identity, revision, layout, primary_display_id))
        return MonitorProfile(profile_id, name, revision, scopes, primary_display_id)

    @staticmethod
    def _check_version(db):
        if db.execute("PRAGMA user_version").fetchone()[0] != PROFILE_SCHEMA_VERSION:
            raise ValueError("Unsupported monitor profile database version")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=DEFAULT_PROFILE_DATABASE)
    parser.add_argument("profile", type=Path, help="JSON file describing one monitor")
    args = parser.parse_args(argv)
    try:
        document = json.loads(args.profile.read_text(encoding="utf-8"))
        profile = MonitorProfiles(args.database).save(document["id"], document["name"],
                                                       document.get("displays", ()),
                                                       document.get("primary_display_id"))
    except (OSError, sqlite3.Error, TypeError, KeyError, ValueError) as error:
        parser.error(str(error))
    print(f"{profile.id}\t{profile.name}\t{profile.layout_revision}")
    return 0
