"""Persistent review queue and monitor-scoped PNG templates for V3."""

from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import re
import sqlite3
from tempfile import NamedTemporaryFile
import os
import unicodedata

import cv2
import numpy as np

from .monitor_profiles import LEGACY_MONITORS
from .recognition import ICON_COLORS, enrolled_glyph, icon_assets, icon_id


MAX_CROP_BYTES = 4 * 1024 * 1024


def monitor_scope(identity, profile=None):
    if profile is not None:
        return f"profile-{profile.id}", profile.name
    if identity.upper() in LEGACY_MONITORS:
        return identity.lower(), identity.upper()
    key = unicodedata.normalize("NFKC", identity).casefold()
    return f"unregistered-{sha256(key.encode()).hexdigest()}", identity


def _label(value):
    name = unicodedata.normalize("NFC", value.strip())
    if not (1 <= len(name) <= 64 and name[0].isalnum()
            and all(char.isalnum() or char in " _-" for char in name)
            and not re.fullmatch(r"CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]", name, re.IGNORECASE)):
        raise ValueError("Use 1–64 letters, numbers, spaces, hyphens or underscores for the icon name")
    if name.casefold() in {icon_id(path).casefold() for path in icon_assets()}:
        raise ValueError("This name belongs to a built-in icon")
    return name


def _publish(path, crop):
    """Atomically publish a complete file without replacing an existing label."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(crop)
    try:
        try:
            os.link(temporary, path)
        except FileExistsError:
            if path.read_bytes() != crop:
                raise ValueError("A different image already exists under this name")
    finally:
        temporary.unlink(missing_ok=True)


class IconReview:
    def __init__(self, directory):
        self.root = Path(directory)
        self.database = self.root / "review.sqlite3"

    def _connect(self):
        db = sqlite3.connect(self.database, timeout=.5)
        db.row_factory = sqlite3.Row
        return db

    def _start(self, db):
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS icons (
            id INTEGER PRIMARY KEY, monitor_key TEXT NOT NULL, monitor_name TEXT NOT NULL,
            color TEXT NOT NULL, digest TEXT NOT NULL, crop BLOB, created_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending', label TEXT, label_key TEXT,
            UNIQUE (monitor_key, color, digest), UNIQUE (monitor_key, label_key)
        )""")

    def queue_capture(self, result, scope):
        """Read only crops owned by this published capture."""
        monitor_key, monitor_name = scope
        capture = result.snapshot["capture_id"]
        root = result.path.parent.resolve() / f"dmi_{capture}_unfamiliar"
        rows = []
        for candidate in result.diagnostics.get("unfamiliar_icons", ()):
            if (candidate["color"] not in ICON_COLORS
                    or not re.fullmatch(r"element_[0-9]+", candidate["element_id"])):
                continue
            path = root / f"{candidate['element_id']}.png"
            if path.is_symlink() or path.parent.resolve() != root or path.stat().st_size > MAX_CROP_BYTES:
                continue
            crop = path.read_bytes()
            if not crop.startswith(b"\x89PNG\r\n\x1a\n"):
                continue
            rows.append((monitor_key, monitor_name, candidate["color"], sha256(crop).hexdigest(),
                         crop, datetime.now(timezone.utc).isoformat()))
        if rows:
            self.root.mkdir(parents=True, exist_ok=True)
            with closing(self._connect()) as db, db:
                self._start(db)
                db.executemany("INSERT INTO icons (monitor_key, monitor_name, color, digest, crop, created_at) "
                               "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(monitor_key, color, digest) DO NOTHING", rows)

    def pending(self):
        if not self.database.exists():
            return []
        with closing(self._connect()) as db:
            return [dict(row) for row in db.execute(
                "SELECT id, monitor_name, color, created_at FROM icons WHERE status='pending' ORDER BY id LIMIT 50")]

    def crop(self, candidate_id):
        if not self.database.exists():
            return None
        with closing(self._connect()) as db:
            row = db.execute("SELECT crop FROM icons WHERE id=? AND status='pending'", (candidate_id,)).fetchone()
            return row["crop"] if row is not None else None

    def review(self, candidate_id, name=None):
        label = _label(name) if name is not None else None
        if not self.database.exists():
            raise LookupError("This icon is no longer available")
        with closing(self._connect()) as db, db:
            self._start(db)
            row = db.execute("SELECT * FROM icons WHERE id=?", (candidate_id,)).fetchone()
            if row is None:
                raise LookupError("This icon is no longer available")
            status = "approved" if label is not None else "dismissed"
            if row["status"] == status and row["label"] == label:
                return
            if row["status"] != "pending":
                raise ValueError("This icon has already been reviewed")
            if label is not None:
                crop = row["crop"]
                image = cv2.imdecode(np.frombuffer(crop, dtype=np.uint8), cv2.IMREAD_COLOR)
                if enrolled_glyph(image, row["color"]) is None:
                    raise ValueError("The crop could not be used as a clear template of this colour")
                try:
                    db.execute("UPDATE icons SET status=?, label=?, label_key=?, crop=NULL WHERE id=?",
                               (status, label, label.casefold(), candidate_id))
                except sqlite3.IntegrityError as error:
                    raise ValueError("This icon name is already in use for this monitor") from error
                _publish(self._path(row["monitor_key"], row["color"], label), crop)
            else:
                db.execute("UPDATE icons SET status=?, crop=NULL WHERE id=?", (status, candidate_id))

    def _path(self, monitor_key, color, label):
        return self.root / "dataset" / monitor_key / color / f"{label}.png"

    def approved_paths(self, monitor_key):
        if not self.database.exists():
            return ()
        with closing(self._connect()) as db:
            rows = db.execute("SELECT color, label, digest FROM icons WHERE monitor_key=? "
                              "AND status='approved' ORDER BY id", (monitor_key,)).fetchall()
        paths = []
        for row in rows:
            path = self._path(monitor_key, row["color"], row["label"])
            try:
                if sha256(path.read_bytes()).hexdigest() == row["digest"]:
                    paths.append(path)
            except OSError:
                continue
        return tuple(paths)
