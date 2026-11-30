"""Read-only experimental SENSE projection exported from V2 (1201b74)."""
from copy import deepcopy
from collections import deque
import hashlib
import json
import math
from pathlib import Path
import time
from threading import Lock
from uuid import uuid4

import cv2
import numpy as np

from dmi_robot_master.integration.shared.calibration.calibration import read_json, transform_point
from dmi_robot_master.integration.shared.projection.publication import project_pixels
from dmi_robot_master.integration.shared.calibration.sense_calibration import ALIASES, MODEL, REFERENCE_PATH, _geometry, validate_offline
from dmi_robot_master.integration.v2 import registration as v2_registration
from dmi_robot_master.integration.v2.locked_targets import is_confirmation


def _covered(document, target, recorded_pixel, *, confirmation=False):
    if (target['kind'] != 'button' and not confirmation) or target['display'] not in ('left', 'right'):
        return False
    return cv2.pointPolygonTest(np.asarray(document['geometry'][target['display']], np.float32),
                               tuple(map(float, recorded_pixel)), False) >= 0


def _inspection_reference(reference, screen, target):
    """Explicit read-only reference identities; never detected/action coordinates."""
    key = None
    if (target['display'] == 'left' and target['kind'] == 'button'
            and target['label'] == 'left/button/yes'):
        key = ALIASES.get((screen, 'left', 'button', 'yes'))
    elif (target['display'] == 'left' and target['kind'] == 'box'
            and target['label'] == 'left/box/box_16'
            and screen in ('Driver ID', 'Level', 'Main', 'Train Running Number')):
        key = ('ACK_SCREEN', 'ACK')
    if key is None:
        return None
    entry = reference[MODEL]['screens'][key[0]]['buttons'][key[1]]
    return {'reference_identity': list(key), 'reference_xy_mm': [entry['x'], entry['y']]}


class RecordedTestProjector:
    """Same observation interface and detector; a visibly unverified XY projector."""
    experimental_recorded_test = True  # Stable mode identity, including while XY is invalidated.

    def __init__(self, source_info, calibration_path, origin_epoch, *, reference_path=REFERENCE_PATH, stable_registration=False,
                 recover_alignment=False, allow_unverified_left=False):
        if recover_alignment and not stable_registration:
            raise ValueError('Alignment recovery requires fixed session registration')
        if allow_unverified_left and not stable_registration:
            raise ValueError('Unverified left-button testing requires fixed session registration')
        self.source_info = deepcopy(source_info)
        self.calibration_path = Path(calibration_path)
        self.reference_path = Path(reference_path)
        self.context = None
        self.error = None
        self.origin_epoch = origin_epoch
        self._recorded_stamp = None
        self._recorded_document = None
        self._recorded_digest = None
        self.stable_registration = stable_registration
        self.recover_alignment = recover_alignment
        self.allow_unverified_left = allow_unverified_left
        self._recorded_reference = None
        self._registration_lock = Lock()
        self._registration_epoch = 0
        self._registration_setups = 0
        self.reset_registration()
        self.load()

    def reset_registration(self):
        """Explicit new setup/origin: no old matrix or observations may survive."""
        with self._registration_lock:
            self._registration_setups += 1
            self._clear_registration()

    def _clear_registration(self):
        """Caller holds the short state lock; no loading or geometry work here."""
        self._registration_epoch += 1
        self._view_anchor = None
        self._session_registration = None
        self._registration_samples = deque(maxlen=5)
        self._registration_context = None
        self._registration_session = None
        self._registration_index = -1
        self._registration_receipt = None
        self._registration_id = None
        self._registration_invalidated = False
        self._registration_invalid_reason = None
        self._registration_state = 'acquiring'
        self._registration_reason = 'Waiting for three consistent current monitor measurements'

    def _registration_basis(self):
        return (json.dumps(self.source_info, sort_keys=True), self.origin_epoch,
                self._recorded_digest, str(self.calibration_path),
                json.dumps(self.context, sort_keys=True), self.recover_alignment,
                self.allow_unverified_left)

    @staticmethod
    def _close_geometry(a, b):
        return all(np.max(np.abs(np.asarray(a[s])-b[s])) <= 4 for s in ('left', 'right'))

    def _aligned_geometry(self, a, b):
        # Operator-approved fixed-setup experiment only. Acquisition and direct
        # target evidence retain their separate four-pixel consistency bounds.
        if not self.recover_alignment:
            return self._close_geometry(a, b)
        return v2_registration.recovery_aligned_geometry(a, b)

    @staticmethod
    def _median_geometry(group):
        return v2_registration.median_geometry(group)

    @staticmethod
    def _finite_monitor(document, matrix, geometry):
        return v2_registration.finite_monitor(document, matrix, geometry)

    def invalidate_registration(self, reason):
        """Latch invalidation without waiting for loading or geometry work."""
        with self._registration_lock:
            self._invalidate_registration(reason)

    def _invalidate_registration(self, reason):
        """Caller holds the state lock."""
        self._registration_epoch += 1
        self._registration_invalidated = True
        self._registration_invalid_reason = reason+'; stop/start observation to register again'
        self._registration_samples.clear()
        self._session_registration = None
        self._registration_state = 'invalidated'
        self._registration_reason = self._registration_invalid_reason

    def _evaluate_registration(self, document, samples, anchor, needs_matrix, frame_size, *, recovering=False):
        """Detached V2 calculation; this owner retains all synchronization/state."""
        return v2_registration.evaluate_registration(
            self, document, samples, anchor, needs_matrix, frame_size,
            normalize_geometry=_geometry, recovering=recovering)

    def observe_geometry(self, observation):
        """Only the full worker admits fresh geometry, never inspection reads.

        Snapshot and commit are short and atomic. File/geometry work runs outside
        the lock; an intervening invalidation or reset discards that entire update.
        """
        if not self.stable_registration:
            return
        with self._registration_lock:
            epoch = self._registration_epoch
            setup = self._registration_setups
        geometry_check = False
        try:
            document, digest = self.load()
            with self._registration_lock:
                if self._registration_invalidated or setup != self._registration_setups:
                    return
                if document is not self._recorded_document or digest != self._recorded_digest:
                    return
                epoch = self._registration_epoch
                old_context, old_session = self._registration_context, self._registration_session
                last_index, last_receipt = self._registration_index, self._registration_receipt
                samples = list(self._registration_samples)
                anchor = deepcopy(self._view_anchor)
                needs_matrix = self._session_registration is None
                recovering = self._registration_state == 'alignment_pending'
            basis = self._registration_basis()
            session = (observation.source_id, observation.session_id, observation.frame_size)
            if ((old_context is not None and basis != old_context)
                    or (old_session is not None and session != old_session)):
                with self._registration_lock:
                    if epoch == self._registration_epoch and not self._registration_invalidated:
                        self._invalidate_registration('Registration source, session or origin changed')
                return
            age = time.monotonic()-observation.received_at+observation.upstream_age_seconds
            if not math.isfinite(age) or not 0 <= age <= 1.5:
                with self._registration_lock:
                    if epoch == self._registration_epoch and not self._registration_invalidated:
                        self._registration_epoch += 1
                        self._registration_samples.clear()
                        self._registration_state = 'alignment_pending'
                        self._registration_reason = 'Registration requires fresh measured geometry'
                return
            if (observation.capture_index <= last_index or
                    (last_receipt is not None and observation.received_at <= last_receipt)):
                return
            if list(observation.frame_size) != document['frame_size']:
                raise ValueError('Current image size differs from the recorded mapping')
            geometry_check = True
            raw = (observation.layout_evidence or {}).get('monitor_geometry', {})
            if (observation.direct_evidence.get('right_visibility') != 'clear'
                    or any(observation.result[s+'_display'].get('visibility', 'clear') != 'clear'
                           for s in ('left', 'right'))):
                raise ValueError('Clear current measured monitor geometry is required')
            measured = _geometry({s: raw[s+'_display']['corners'] for s in ('left', 'right')},
                                 observation.frame_size)
            if last_receipt is not None and observation.received_at-last_receipt > 1.5:
                samples.clear()
            samples = (samples+[measured])[-5:]
            anchor, matrix, state, reason, invalid = self._evaluate_registration(
                document, samples, anchor, needs_matrix, observation.frame_size, recovering=recovering)
            with self._registration_lock:
                if (epoch != self._registration_epoch or self._registration_invalidated
                        or observation.capture_index <= self._registration_index
                        or (self._registration_receipt is not None and
                            observation.received_at <= self._registration_receipt)):
                    return
                if invalid:
                    self._invalidate_registration(invalid)
                    return
                # Another acquisition cannot replace a matrix established since
                # this calculation's snapshot (the full worker is its sole owner).
                if matrix is not None and self._session_registration is not None:
                    return
                self._registration_context, self._registration_session = basis, session
                self._registration_index, self._registration_receipt = observation.capture_index, observation.received_at
                self._registration_samples = deque(samples, maxlen=5)
                if (self.recover_alignment and state == 'alignment_pending'
                        and self._registration_state != 'alignment_pending'):
                    self._registration_samples.clear()
                if matrix is not None:
                    self._view_anchor, self._session_registration = anchor, matrix
                    self._registration_id = uuid4().hex
                if state != self._registration_state and self._session_registration is not None:
                    self._registration_epoch += 1
                self._registration_state, self._registration_reason = state, reason
        except (OSError, ValueError, KeyError, TypeError, cv2.error) as exc:
            with self._registration_lock:
                if epoch != self._registration_epoch or self._registration_invalidated:
                    return
                if self._view_anchor is not None:
                    if self.recover_alignment and geometry_check:
                        self._registration_epoch += 1
                        self._registration_samples.clear()
                        self._registration_state = 'alignment_pending'
                        self._registration_reason = str(exc)+'; waiting for the original monitor pose'
                    else:
                        self._invalidate_registration(str(exc))
                else:
                    self._registration_samples.clear()
                    self._registration_state, self._registration_reason = 'acquiring', str(exc)

    def load(self):
        with self._registration_lock:
            invalidations = self._registration_epoch
        stamp = tuple((p.stat().st_ino, p.stat().st_size, p.stat().st_mtime_ns, p.stat().st_ctime_ns)
                      for p in (self.calibration_path, self.reference_path))
        if stamp != self._recorded_stamp:
            raw = self.calibration_path.read_bytes()
            document = read_json(self.calibration_path)
            if self.calibration_path.read_bytes() != raw:
                raise ValueError("Calibration changed while reading")
            digest = hashlib.sha256(raw).hexdigest()
            validate_offline(document, reference_path=self.reference_path)
            reference = read_json(self.reference_path) if self.stable_registration else None
            # A keypad fit must not be extrapolated through its projective horizon.
            corners = np.asarray(document['geometry']['left'] + document['geometry']['right'])
            denominators = np.column_stack((corners, np.ones(len(corners)))) @ np.asarray(
                document['models']['homography']['matrix'])[2]
            if not ((denominators > 1e-9).all() or (denominators < -1e-9).all()):
                raise ValueError('Saved homography is not finite across the SENSE monitor')
            if self.source_info.get('kind') != 'remote_bridge' or self.source_info.get('simulation') is not False:
                raise ValueError('Recorded experimental mapping requires the live Pi HTTP camera')
            settings = document['camera']['settings']
            if (self.source_info.get('rotation_clockwise', 0) != settings['rotation_clockwise']
                    or self.source_info.get('mirror_horizontal', False) != settings['mirror_horizontal']
                    or settings.get('crop') is not None):
                raise ValueError('Camera rotation/crop differs from the recorded mapping')
            with self._registration_lock:
                # Loading/validation ran outside the lock. A concurrent stop or
                # origin invalidation must survive this older reload operation.
                if (invalidations == self._registration_epoch
                        and not self._registration_invalidated):
                    self._clear_registration()
                else:
                    self._registration_epoch += 1
                self._recorded_document, self._recorded_digest = document, digest
                self._recorded_reference = reference
                self.context = {'camera': deepcopy(document['camera']), 'origin': deepcopy(document['origin'])}
                self._recorded_stamp = stamp
        with self._registration_lock:
            return self._recorded_document, self._recorded_digest

    @staticmethod
    def _view_matrix(document, measured):
        current = np.asarray(measured['right'], np.float32)
        recorded = np.asarray(document['geometry']['right'], np.float32)
        if cv2.contourArea(current, oriented=True) * cv2.contourArea(recorded, oriented=True) <= 0:
            raise ValueError('Current monitor corner orientation differs from the recorded view')
        matrix = cv2.getPerspectiveTransform(current, recorded)
        if not np.isfinite(matrix).all() or abs(np.linalg.det(matrix)) < 1e-12:
            raise ValueError('Current measured monitor cannot define a finite view registration')
        return matrix

    @staticmethod
    def _left_border_disagreement(document, matrix, measured):
        registered = np.asarray([transform_point(matrix, pixel) for pixel in measured['left']])
        return float(np.max(np.abs(registered - np.asarray(document['geometry']['left']))))

    def _registered_view(self, document, geometry, frame_size, *, require_left=False):
        """Snapshot matrix/anchor/identity atomically; validate geometry outside."""
        if list(frame_size) != document['frame_size']:
            raise ValueError('Current image size differs from the recorded mapping')
        measured = _geometry(geometry, frame_size)
        if self.stable_registration:
            with self._registration_lock:
                if document['calibration_id'] != self._recorded_document['calibration_id']:
                    raise ValueError('Recorded model changed during projection')
                basis = self._registration_basis()
                if self._session_registration is not None and self._registration_context != basis:
                    self._invalidate_registration('Registration model, source or origin changed')
                if self._registration_invalidated:
                    raise ValueError(self._registration_invalid_reason)
                if self._registration_state != 'locked' or self._session_registration is None:
                    raise ValueError(self._registration_reason)
                matrix = self._session_registration.copy()
                anchor = deepcopy(self._view_anchor)
                registration_id, epoch = self._registration_id, self._registration_epoch
        else:
            anchor, registration_id, epoch = self._view_anchor, None, None
        if anchor is not None and not self._aligned_geometry(measured, anchor):
            raise ValueError('View changed since camera start; stop/start camera to register its measured borders again')
        if not self.stable_registration:
            matrix = self._view_matrix(document, measured)
        else:
            self._finite_monitor(document, matrix, measured)
        if require_left:
            discrepancy = self._left_border_disagreement(document, matrix, measured)
            if discrepancy > 4 and not self.allow_unverified_left:
                raise ValueError('Measured left borders do not agree with the saved SENSE mapping within 4 px')
        if self.stable_registration:
            with self._registration_lock:
                if (epoch != self._registration_epoch or self._registration_invalidated
                        or self._registration_state != 'locked'):
                    raise ValueError(self._registration_invalid_reason or 'Registration changed during projection')
        elif self._view_anchor is None:
            self._view_anchor = deepcopy(measured)
        return matrix, registration_id, epoch

    def registration(self, document, geometry, frame_size, *, require_left=False):
        """Return a detached matrix; reads never acquire or refresh registration."""
        return self._registered_view(document, geometry, frame_size, require_left=require_left)[0]

    def project(self, result, evidence, *, frame_size):
        snapshot = project_pixels(result, frame_size=frame_size)
        snapshot.update(simulation=False, calibration_valid=False, calibration_provenance='recorded_experimental',
                        experimental_recorded_test=True)
        for target in snapshot['targets'].values():
            target.update(mm=None, usable=False)
        epoch = None
        try:
            document, _ = self.load()
            if self.stable_registration:
                with self._registration_lock:
                    reference = self._recorded_reference
                for target in snapshot['targets'].values():
                    info = _inspection_reference(reference, snapshot['screen'], target)
                    if info is not None:
                        target.update(info)
            if result['right_display']['visibility'] != 'clear':
                raise ValueError('Clear measured monitor geometry is required for experimental projection')
            geometry = {side: result[f'{side}_display']['geometry']['corners'] for side in ('left', 'right')}
            registration, registration_id, epoch = self._registered_view(document, geometry, frame_size)
            snapshot.update(calibration_id=document['calibration_id'],
                            experimental_max_error_mm=document['models']['homography']['max_error_mm'],
                            experimental_view_registration=registration.tolist())
            left_disagreement = (self._left_border_disagreement(document, registration, geometry)
                                 if self.stable_registration else None)
            for target in snapshot['targets'].values():
                if target['display'] == 'left' and left_disagreement is not None:
                    target['left_border_disagreement_px'] = left_disagreement
                if ('reference_xy_mm' in target and target['display'] == 'left'
                        and cv2.pointPolygonTest(np.asarray(geometry['left'], np.float32),
                            tuple(map(float, target['pixel'])), False) >= 0):
                    probe = transform_point(registration, target['pixel'])
                    if cv2.pointPolygonTest(np.asarray(document['geometry']['left'], np.float32), probe, False) >= 0:
                        target['inspection_xy_mm'] = transform_point(document['models']['homography']['matrix'], probe)
                        target['reference_error_mm'] = math.dist(target['inspection_xy_mm'], target['reference_xy_mm'])
                        if target['kind'] == 'box':
                            try:
                                self.registration(document, geometry, frame_size, require_left=True)
                            except ValueError as exc:
                                target['mapping_error'] = str(exc)
                confirmation = self.stable_registration and is_confirmation(target, snapshot['screen'])
                if (target['kind'] != 'button' and not confirmation) or target['display'] not in ('left', 'right'):
                    continue
                current_region = np.asarray(geometry[target['display']], np.float32)
                if cv2.pointPolygonTest(current_region, tuple(map(float, target['pixel'])), False) < 0:
                    continue
                if target['display'] == 'left':
                    try:
                        self.registration(document, geometry, frame_size, require_left=True)
                    except ValueError as exc:
                        target['mapping_error'] = str(exc)
                        continue
                # Output pixel centres stay in the current original image. Only
                # the transform input/coverage test uses registered coordinates.
                recorded_pixel = transform_point(registration, target['pixel'])
                if _covered(document, target, recorded_pixel, confirmation=confirmation):
                    target['mm'] = transform_point(document['models']['homography']['matrix'], recorded_pixel)
            if self.stable_registration:
                with self._registration_lock:
                    if (epoch != self._registration_epoch or self._registration_invalidated
                            or self._registration_state != 'locked'):
                        raise ValueError(self._registration_invalid_reason or 'Registration changed during projection')
                    snapshot['experimental_registration_id'] = registration_id
            self.error = None
        except (OSError, ValueError, KeyError, TypeError, cv2.error) as exc:
            self.error = str(exc)
            for target in snapshot['targets'].values():
                target.update(mm=None, usable=False)
                target.pop('inspection_xy_mm', None)
                target.pop('reference_error_mm', None)
                target.pop('left_border_disagreement_px', None)
            snapshot['calibration_id'] = None
            if self.stable_registration:
                snapshot.pop('experimental_view_registration', None)
        if self.stable_registration:
            with self._registration_lock:
                if epoch is not None and (epoch != self._registration_epoch or self._registration_invalidated
                                          or self._registration_state != 'locked'):
                    self.error = self._registration_invalid_reason or 'Registration changed during projection'
                    for target in snapshot['targets'].values():
                        target.update(mm=None, usable=False)
                        target.pop('inspection_xy_mm', None)
                        target.pop('reference_error_mm', None)
                        target.pop('left_border_disagreement_px', None)
                    snapshot['calibration_id'] = None
                    snapshot.pop('experimental_view_registration', None)
                snapshot.update(experimental_registration_id=self._registration_id,
                                experimental_registration_state=self._registration_state,
                                experimental_registration_samples=len(self._registration_samples),
                                experimental_alignment_recovery=self.recover_alignment,
                                experimental_monitor_tolerance_px=20 if self.recover_alignment else 4)
                snapshot['experimental_allow_unverified_left'] = self.allow_unverified_left
        return snapshot, {}

