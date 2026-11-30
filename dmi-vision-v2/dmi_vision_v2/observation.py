"""Run the existing V2 detector and lock on one independent source."""
from copy import deepcopy
from pathlib import Path
import time

import cv2

from dmi_computer_vision.src.dmi.api import VisionSession
from dmi_computer_vision.src.dmi.shared.mode_observation import observe_modes
from dmi_computer_vision.src.dmi.shared.output.annotation import annotate_frame
from dmi_computer_vision.src.dmi.shared.output.json_writer import compact_state
from dmi_robot_master.integration.shared.acquisition.camera import RemoteCamera, ReplayCamera, RobotCamera
from dmi_robot_master.integration.shared.projection.recorded_test import RecordedTestProjector
from dmi_robot_master.integration.v2.locked_targets import inspection_result
from dmi_robot_master.integration.v2.policy import POLICY
from dmi_robot_master.integration.v2.screen_lock import ScreenLock
from dmi_robot_master.integration.v2.screen_profiles import region_at


def _open_source(source, info):
    if source.kind == 'file':
        return ReplayCamera(info['path'])
    if source.kind == 'bridge':
        return RemoteCamera(source.address, timeout=1., request_fps=10.)
    return RobotCamera(source.address, width=source.width, height=source.height)


def _projector(mapping, info):
    if mapping is None:
        return None, {'status': 'not_configured', 'id': None, 'reason': None}
    try:
        projector = RecordedTestProjector(
            info, Path(mapping.calibration).expanduser(), mapping.origin_epoch,
            reference_path=Path(mapping.reference).expanduser(), **POLICY.projector_options())
        document, digest = projector.load()
    except (OSError, ValueError, TypeError, KeyError, cv2.error) as exc:
        return None, {'status': 'unavailable', 'id': None, 'reason': str(exc)}
    return projector, {'status': 'unavailable', 'id': document['calibration_id'],
                       'sha256': digest, 'reason': 'registration_pending'}


def _snapshot(observation, layout, modes, projector, calibration):
    result = observation.result
    compact = compact_state(result)
    right, left = compact['right_display'], compact['left_display']
    screen = right['state']
    aligned = bool(layout['alignment_valid'] and layout['screen'] == screen)
    targets = {}
    if projector is not None and aligned and layout['elements']:
        locked_result = inspection_result(result, layout)
        projection, _ = projector.project(locked_result, {}, frame_size=observation.frame_size)
        targets = projection['targets']
        registration_id = projection.get('experimental_registration_id')
        available = registration_id is not None and projector.error is None
        calibration = dict(calibration, status='experimental' if available else 'unavailable',
                           reason=projector.error, registration_id=registration_id if available else None)
    confirmed = {}
    for identity, geometry in layout['elements'].items():
        parts = identity.split('/')
        side = parts[0].split('_')[0]
        kind = {'buttons': 'button', 'data_field': 'field', 'boxes': 'box'}.get(parts[1], parts[1])
        label = f'{side}/{kind}/{parts[-1]}'
        if kind == 'field':
            label = 'right/field/input'
        if kind == 'button' and side == 'right' and parts[-1].startswith('digit_'):
            label = f'KEY_{parts[-1][6:]}'
        measured = region_at(result, tuple(parts)) if aligned else None
        target = targets.get(label, {})
        confirmed[identity] = {
            'kind': kind, 'display': side, 'pixel': geometry['center'], 'corners': geometry['corners'],
            'active': measured.get('active') if measured else None,
            'mm': target.get('mm'),
            'mapping_reason': None if target.get('mm') is not None else (
                target.get('mapping_error') or calibration['reason'] or
                ('no_compatible_mapping' if calibration['status'] != 'experimental' else 'outside_mapping_rules')),
        }
    return {
        'status': 'complete' if layout['state'] == 'LOCKED' and aligned else 'partial',
        'lock_state': layout['state'] if aligned or layout['state'] != 'LOCKED' else 'PARTIAL_LOCK',
        'lock_reason': layout['reason'],
        'alignment_valid': aligned,
        'screen': layout['screen'] or screen,
        'frame_size': list(observation.frame_size),
        'capture_index': observation.capture_index,
        'recognized': {'screen': screen, 'titles': {'left': left.get('title'), 'right': right.get('title')},
                       'fields': {name: field['value'] for name, field in right['fields'].items()},
                       'icons': {name: box['icon'] for name, box in left['boxes'].items() if box['icon']},
                       'mode_icons': modes, 'visibility': right['visibility']},
        'confirmed': confirmed, 'missing_required': layout['missing_required'],
        'calibration': calibration,
    }


def _preview(image, result, layout):
    annotated = deepcopy(result)
    ScreenLock.apply_display(annotated, layout)
    image = annotate_frame(image, annotated)
    ScreenLock.draw_missing(image, annotated, layout)
    height, width = image.shape[:2]
    ok, encoded = cv2.imencode('.jpg', image, [cv2.IMWRITE_JPEG_QUALITY, 80])
    return (encoded.tobytes(), width, height) if ok else None


def observe(source, mapping, preview, deadline):
    info = source.metadata()
    projector, calibration = _projector(mapping, info)
    lock = ScreenLock()
    with _open_source(source, info) as camera, VisionSession(
        str(info), contrast_fallback=POLICY.vision.contrast_fallback, collect_layout_evidence=True,
    ) as session:
        while time.monotonic() < deadline:
            packet = camera.read()
            if time.monotonic() >= deadline:
                return
            observation = session.process(packet)
            if time.monotonic() >= deadline:
                return
            if projector is not None:
                projector.observe_geometry(observation)
            lock.observe_full(observation, context=info)
            layout = lock.cached_layout()
            result = observation.result
            picture = _preview(packet.image, result, layout) if preview else None
            modes = observe_modes(packet.image, result)
            yield _snapshot(observation, layout, modes, projector, calibration), picture
