"""Persist validated display calibrations and verify alignment on captured frames."""

import base64
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
from math import dist, isfinite
import sqlite3

import cv2
import numpy as np

from dmi_robot_master.integration.shared.calibration.calibration import transform_point

from .calibration import MAX_CHECK_ERROR_MM, PhysicalFrame, fit_calibration

DEFAULT_ALIGNMENT_CHANGE_MM = 5.0
PATCH_RADIUS = 8
SEARCH_RADIUS = 64


@dataclass(frozen=True)
class CalibrationSetup:
    id: str
    camera_id: str
    source_id: str
    physical_frame: PhysicalFrame
    resolution: tuple[int, int]
    crop: tuple[int, int, int, int] | None
    zoom: float
    lens_id: str

    def __post_init__(self):
        if not all(isinstance(s, str) and s.strip()
                   for s in (self.id, self.camera_id, self.source_id, self.lens_id)):
            raise ValueError("Calibration setup requires source, camera, lens and setup IDs")
        if isinstance(self.physical_frame, dict):
            object.__setattr__(self, "physical_frame", PhysicalFrame(**self.physical_frame))
        if not isinstance(self.physical_frame, PhysicalFrame):
            raise ValueError("Calibration setup requires a physical coordinate frame")
        object.__setattr__(self, "resolution", tuple(self.resolution))
        if len(self.resolution) != 2 or any(type(n) is not int or n < 2 for n in self.resolution):
            raise ValueError("Calibration setup requires a native resolution")
        if self.crop is not None:
            object.__setattr__(self, "crop", tuple(self.crop))
            if (len(self.crop) != 4 or any(type(n) is not int or n < 0 for n in self.crop)
                    or not all(self.crop[2:])):
                raise ValueError("Calibration crop must be [x, y, width, height]")
        if type(self.zoom) not in (int, float) or not isfinite(self.zoom) or self.zoom <= 0:
            raise ValueError("Calibration zoom must be finite and positive")
        object.__setattr__(self, "zoom", float(self.zoom))


def _encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def alignment_threshold(value):
    if type(value) not in (int, float) or not isfinite(value) or value <= 0:
        raise ValueError("Alignment change threshold must be finite and positive")
    return float(value)


def _patches(image, points, operating_area):
    if len(points) != 4:
        raise ValueError("Select four static landmarks on the same physical reference plane")
    contour = np.asarray(operating_area, dtype=np.float32)
    grayscale = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    height, width = grayscale.shape
    patches = []
    centers = []
    for point in points:
        x, y = center = tuple(round(n) for n in point)
        if (not PATCH_RADIUS <= x < width - PATCH_RADIUS or not PATCH_RADIUS <= y < height - PATCH_RADIUS
                or cv2.pointPolygonTest(contour, center, False) < 0):
            raise ValueError("Landmark must be in the calibrated area and have room for a patch")
        if any(dist(center, old) <= 2 * PATCH_RADIUS for old in centers):
            raise ValueError("Landmark patches must be distinct")
        patch = grayscale[y-PATCH_RADIUS:y+PATCH_RADIUS+1, x-PATCH_RADIUS:x+PATCH_RADIUS+1]
        if patch.std() < 10:
            raise ValueError("Choose a landmark with more local contrast")
        if _match(grayscale, center, patch) != center:
            raise ValueError("Choose a landmark that is unique in its search area")
        centers.append(center)
        patches.append({"pixel": center, "image": base64.b64encode(patch.tobytes()).decode("ascii")})
    if cv2.contourArea(cv2.convexHull(np.asarray(centers, dtype=np.float32))) < .45 * cv2.contourArea(contour):
        raise ValueError("Spread the four landmarks around the calibrated area")
    return patches


class CalibrationStore:
    def __init__(self, profiles):
        self.profiles = profiles

    def save(self, profile, display_id, setup, physical_frame, fit_points, check_points,
             image, landmarks, *, reviewed_outliers=(), fixed_reference=False,
             evaluation_max_mm=MAX_CHECK_ERROR_MM, reference_images=()):
        """Store an evaluation. Only a passing revision within the operational budget becomes active."""
        if setup.physical_frame != physical_frame:
            raise ValueError("The setup and calibration must use the same physical frame")
        if not isinstance(image, np.ndarray) or image.dtype != np.uint8 or image.shape != (*setup.resolution[::-1], 3):
            raise ValueError("Use the frozen native BGR image for this setup")
        current = self.profiles.lookup(profile.id)
        scope = next((scope for scope in profile.native_scopes(*setup.resolution)
                      if scope.display_id == display_id), None)
        if current != profile or scope is None:
            raise ValueError("Select a current registered display layout before calibrating")
        result = fit_calibration(scope, physical_frame, fit_points, check_points,
                                 reviewed_outliers=reviewed_outliers, evaluation_max_mm=evaluation_max_mm)
        if result.accepted and fixed_reference is not True:
            raise ValueError("Confirm that the landmarks are fixed to the declared physical reference")
        patches = _patches(image, landmarks, result.operating_area) if result.accepted else []
        if patches:
            for other in reference_images:
                if other.dtype != image.dtype or other.shape != image.shape:
                    raise ValueError("All reference images must share the native image basis")
                gray = cv2.cvtColor(other, cv2.COLOR_BGR2GRAY)
                for item in patches:
                    pixel, patch = _decode_patch(item)
                    match = _match(gray, pixel, patch)
                    if match is None or dist(pixel, match) > 3:
                        raise ValueError("Static landmarks must stay visible and within 3 px across reference images")
        active = result.accepted and result.metrics.max_mm <= MAX_CHECK_ERROR_MM
        document = {
            "schema_version": 1, "profile_id": profile.id, "layout_revision": profile.layout_revision,
            "setup": asdict(setup), "result": asdict(result), "landmarks": patches,
            "fit_points": [asdict(point) for point in fit_points],
            "check_points": [asdict(point) for point in check_points],
            "evaluation_max_mm": evaluation_max_mm, "operational": active,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        return self._append(profile, display_id, setup.id, active, document), result

    def invalidate(self, profile, display_id, setup_id):
        """Retire the active mapping when a change cannot be verified visually."""
        if not any(scope.display_id == display_id for scope in profile.displays):
            raise ValueError("Select a registered display to invalidate")
        event = {"schema_version": 1, "event": "invalidated", "profile_id": profile.id,
                 "display_id": display_id, "setup_id": setup_id, "created_at": datetime.now(timezone.utc).isoformat()}
        return self._append(profile, display_id, setup_id, -1, event)

    def history(self, profile_id, display_id, setup_id, *, limit=-1):
        """Return validation attempts and invalidations, newest first."""
        if not self.profiles.path.exists():
            return ()
        with closing(sqlite3.connect(self.profiles.path.resolve().as_uri() + "?mode=ro", uri=True,
                                     timeout=.25)) as db:
            if not _has_calibrations(db):
                return ()
            rows = db.execute("SELECT id, document FROM calibrations WHERE profile=? AND display=? "
                              "AND setup=? ORDER BY rowid DESC LIMIT ?", (profile_id, display_id, setup_id, limit))
            return tuple({"id": revision, **json.loads(payload)} for revision, payload in rows
                         if sha256(payload.encode()).hexdigest() == revision)

    def recent(self, *, limit=100):
        """List recent revisions with their registered monitor names across setups."""
        if not self.profiles.path.exists():
            return ()
        with closing(sqlite3.connect(self.profiles.path.resolve().as_uri() + "?mode=ro", uri=True,
                                     timeout=.25)) as db:
            if not _has_calibrations(db):
                return ()
            rows = db.execute(
                "SELECT c.id, p.id, p.name, c.display, c.document FROM calibrations c "
                "JOIN profiles p ON p.id = c.profile ORDER BY c.rowid DESC LIMIT ?", (limit,),
            )
            return tuple((monitor_id, name, display_id, {"id": revision, **json.loads(payload)})
                         for revision, monitor_id, name, display_id, payload in rows
                         if sha256(payload.encode()).hexdigest() == revision)

    def _append(self, profile, display_id, setup_id, status, document):
        payload = _encoded(document)
        revision = sha256(payload.encode()).hexdigest()
        with closing(sqlite3.connect(self.profiles.path, timeout=1)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT revision FROM profiles WHERE id = ?", (profile.id,)).fetchone()
            if row != (profile.layout_revision,):
                raise ValueError("The monitor layout changed while calibrating")
            db.execute("CREATE TABLE IF NOT EXISTS calibrations ("
                       "id TEXT PRIMARY KEY, profile TEXT NOT NULL, display TEXT NOT NULL, "
                       "setup TEXT NOT NULL, accepted INTEGER NOT NULL, document TEXT NOT NULL)")
            db.execute("INSERT INTO calibrations VALUES (?, ?, ?, ?, ?, ?)",
                       (revision, profile.id, display_id, setup_id, status, payload))
        return revision

    def active(self, profile, setup, source_id, threshold):
        states, records = {}, {}
        for scope in profile.displays:
            states[scope.display_id] = {"status": "unavailable", "id": None, "reason": "missing_calibration"}
        if setup is None or setup.source_id != source_id:
            for state in states.values():
                state["reason"] = "setup_unverified"
            return ManagedCalibration(states, records, threshold)
        try:
            with closing(sqlite3.connect(self.profiles.path.resolve().as_uri() + "?mode=ro", uri=True,
                                         timeout=.25)) as db:
                if _has_calibrations(db):
                    for display_id, state in states.items():
                        row = db.execute("SELECT id, document, accepted FROM calibrations WHERE profile=? AND display=? "
                                         "AND setup=? AND accepted<>0 ORDER BY rowid DESC LIMIT 1",
                                         (profile.id, display_id, setup.id)).fetchone()
                        if row is not None:
                            if row[2] == -1:
                                state["reason"] = "recalibration_required"
                                continue
                            try:
                                records[display_id] = _load(row[:2], profile, display_id, setup)
                            except (KeyError, TypeError, ValueError) as error:
                                state["reason"] = str(error)
        except (OSError, sqlite3.Error):
            for state in states.values():
                state["reason"] = "calibration_store_unavailable"
            records.clear()
        return ManagedCalibration(states, records, threshold)


def _has_calibrations(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='calibrations'").fetchone() is not None


def _load(row, profile, display_id, setup):
    revision, payload = row
    if sha256(payload.encode()).hexdigest() != revision:
        raise ValueError("invalid_calibration_record")
    doc = json.loads(payload)
    if (doc["schema_version"] != 1 or doc["profile_id"] != profile.id or
            doc["result"]["display_id"] != display_id):
        raise ValueError("invalid_calibration_record")
    if doc["layout_revision"] != profile.layout_revision or _encoded(doc["setup"]) != _encoded(asdict(setup)):
        raise ValueError("setup_or_layout_changed")
    if (doc["result"]["rejection_reason"] is not None or len(doc["landmarks"]) != 4
            or not 0 <= doc["result"]["metrics"]["max_mm"] <= MAX_CHECK_ERROR_MM):
        raise ValueError("invalid_calibration_record")
    result = doc["result"]
    patches = [_decode_patch(item) for item in doc["landmarks"]]
    return revision, setup, result, patches


def _decode_patch(item):
    return (tuple(item["pixel"]), np.frombuffer(base64.b64decode(item["image"], validate=True), np.uint8)
            .reshape(2 * PATCH_RADIUS + 1, 2 * PATCH_RADIUS + 1))


def _match(image, center, patch):
    x, y = center
    h, w = image.shape
    radius = SEARCH_RADIUS + PATCH_RADIUS
    x0, y0 = max(x-radius, 0), max(y-radius, 0)
    search = image[y0:min(y+radius+1, h), x0:min(x+radius+1, w)]
    if min(search.shape) < 2 * PATCH_RADIUS + 1:
        return None
    scores = cv2.matchTemplate(search, patch, cv2.TM_CCOEFF_NORMED)
    _, peak, _, (dx, dy) = cv2.minMaxLoc(scores)
    scores[max(dy-4, 0):dy+5, max(dx-4, 0):dx+5] = -1
    if peak < .88 or peak - scores.max() < .08:
        return None
    return x0 + dx + PATCH_RADIUS, y0 + dy + PATCH_RADIUS


@dataclass
class ManagedCalibration:
    states: dict
    records: dict
    threshold_mm: float

    def observe(self, frame):
        """Measure relative landmark displacement for the frame being analyzed."""
        if not self.records:
            return {}
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        measurements = {}
        for display_id, (_, setup, result, patches) in self.records.items():
            if setup.resolution != frame.shape[1::-1]:
                measurements[display_id] = "image_basis_changed"
                continue
            try:
                shifts = []
                for pixel, patch in patches:
                    match = _match(gray, pixel, patch)
                    if match is None:
                        break
                    shifts.append(dist(transform_point(result["matrix"], pixel),
                                       transform_point(result["matrix"], match)))
                measurements[display_id] = max(shifts) if len(shifts) == 4 else "landmarks_unverified"
            except (ValueError, FloatingPointError, cv2.error):
                measurements[display_id] = "landmarks_unverified"
        return measurements

    def apply(self, rows, states, samples):
        for display_id, state in states.items():
            state.update(self.states.get(display_id, {}))
            record = self.records.get(display_id)
            if record is None:
                continue
            revision, setup, result, _ = record
            values = [sample.analysis.alignment.get(display_id, "landmarks_unverified")
                      if sample.analysis is not None else "landmarks_unverified" for sample in samples]
            failures = [value for value in values if isinstance(value, str)]
            if failures or not values:
                state["reason"] = failures[0] if failures else "landmarks_unverified"
                continue
            shift = max(values)
            state["alignment_shift_mm"] = shift
            if shift > self.threshold_mm:
                state["reason"] = "significant_alignment_change"
                continue
            if shift + result["metrics"]["max_mm"] > MAX_CHECK_ERROR_MM:
                state["reason"] = "independent_check_required"
                continue
            state.clear()
            state.update(status="available", id=revision, physical_frame_id=setup.physical_frame.id,
                         alignment_shift_mm=shift)
            area = np.asarray(result["operating_area"], dtype=np.float32)
            for row in rows:
                pixel = row.get("centre_px")
                if (row["display_id"] == display_id and pixel is not None and row["geometry_confirmed"]
                        and cv2.pointPolygonTest(area, pixel, False) >= 0):
                    try:
                        row["centre_mm"] = [round(n, 1) for n in transform_point(result["matrix"], pixel)]
                    except (ValueError, FloatingPointError):
                        state["projection_errors"] = state.get("projection_errors", 0) + 1
