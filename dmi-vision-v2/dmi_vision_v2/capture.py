"""One bounded V2 capture, with an atomic JSON handoff."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import multiprocessing
import os
from pathlib import Path
import tempfile
from threading import Event, Lock
import time
from uuid import uuid4

WINDOW_SECONDS = 5.0


class CaptureCancelled(Exception):
    """An operator cancelled the capture before its result was committed."""


class CaptureBusy(Exception):
    """This runner already owns an active capture."""


@dataclass(frozen=True)
class Source:
    kind: str
    address: int | str
    width: int | None = None
    height: int | None = None

    def __post_init__(self):
        if self.kind not in ('camera', 'file', 'bridge'):
            raise ValueError('Use a camera, file or bridge source')
        if self.kind == 'camera':
            if type(self.address) is not int or self.address < 0:
                raise ValueError('Camera index must be a nonnegative integer')
        elif not isinstance(self.address, str) or not self.address.strip():
            raise ValueError('Supply a file path or a frame bridge URL')
        if (self.width is None) != (self.height is None):
            raise ValueError('Supply both image dimensions or neither')
        if self.width is not None and (
            self.kind != 'camera' or any(type(size) is not int or size <= 0
                                         for size in (self.width, self.height))
        ):
            raise ValueError('Only camera sources accept positive integer dimensions')

    def metadata(self):
        info = {'rotation_clockwise': 0, 'mirror_horizontal': False,
                'simulation': self.kind == 'file'}
        if self.kind == 'camera':
            return dict(info, kind='local_camera', index=self.address,
                        requested_size=[self.width, self.height])
        if self.kind == 'file':
            return dict(info, kind='recorded_replay',
                        path=str(Path(self.address).expanduser().resolve()))
        return dict(info, kind='remote_bridge', url=self.address)


@dataclass(frozen=True)
class Mapping:
    calibration: str
    reference: str
    origin_epoch: str

    def __post_init__(self):
        if any(not isinstance(value, str) or not value.strip()
               for value in (self.calibration, self.reference, self.origin_epoch)):
            raise ValueError('Supply the calibration, matching reference and current setup/origin ID')


@dataclass(frozen=True)
class CaptureResult:
    path: Path
    snapshot: dict
    preview: tuple[bytes, int, int] | None


def _write_json(path, snapshot):
    encoded = json.dumps(snapshot, ensure_ascii=False, allow_nan=False, indent=2) + '\n'
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                     prefix='.' + path.stem, suffix='.tmp', delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(encoded)
            stream.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def _run_worker(connection, source, mapping, preview, deadline):
    with connection:
        try:
            from dmi_vision_v2.observation import observe
            for snapshot, picture in observe(source, mapping, preview, deadline):
                connection.send(('observation', time.monotonic(), snapshot, picture))
                if snapshot['status'] == 'complete':
                    return
        except EOFError:
            connection.send(('end', 'recording_ended'))
        except Exception as exc:
            connection.send(('end', f'{type(exc).__name__}: {exc}'))


def _collect(receiver, worker, cancelled, deadline):
    latest, preview, ending = None, None, 'deadline'
    while not cancelled.is_set():
        remaining = deadline - time.monotonic()
        if not receiver.poll(max(0, min(.05, remaining))):
            if remaining <= 0:
                break
            if not worker.is_alive():
                ending = 'capture_worker_exited'
                break
            continue
        try:
            message = receiver.recv()
        except (EOFError, OSError):
            ending = 'capture_worker_exited' if time.monotonic() < deadline else 'deadline'
            break
        if message[0] == 'end':
            if time.monotonic() < deadline:
                ending = message[1]
            break
        _, finished, snapshot, picture = message
        if finished > deadline:
            break
        latest = snapshot
        if picture is not None:
            preview = picture
        if snapshot['status'] == 'complete':
            ending = 'complete_lock'
            break
    return latest, preview, ending


def _stop_worker(worker):
    worker.join(.05)
    if worker.is_alive():
        worker.terminate()
        worker.join(.25)
    if worker.is_alive():
        worker.kill()
        worker.join()
    worker.close()


class CaptureRunner:
    """Allow one capture at a time and make cancellation safe across callers."""

    def __init__(self):
        self._lock = Lock()
        self._cancelled = None

    @property
    def active(self):
        with self._lock:
            return self._cancelled is not None

    def cancel(self):
        with self._lock:
            if self._cancelled is not None:
                self._cancelled.set()
                return True
            return False

    def run(self, source: Source, output_dir, *, mapping: Mapping | None = None,
            preview: bool = False, cancel_event: Event | None = None) -> CaptureResult:
        with self._lock:
            if self._cancelled is not None:
                raise CaptureBusy('A capture is already active')
            cancelled = self._cancelled = cancel_event if cancel_event is not None else Event()
        try:
            started = time.monotonic()
            capture_id = uuid4().hex
            output = Path(output_dir).expanduser().resolve()
            output.mkdir(parents=True, exist_ok=True)
            context = multiprocessing.get_context('spawn')
            receiver, sender = context.Pipe(duplex=False)
            deadline = started + WINDOW_SECONDS
            worker = context.Process(target=_run_worker,
                                     args=(sender, source, mapping, preview, deadline))
            with receiver, sender:
                worker.start()
                sender.close()
                try:
                    snapshot, picture, ending = _collect(receiver, worker, cancelled, deadline)
                finally:
                    _stop_worker(worker)
            if snapshot is None:
                snapshot = {'status': 'partial', 'lock_state': 'ACQUIRING',
                            'lock_reason': 'no_observation', 'alignment_valid': False,
                            'screen': None, 'frame_size': None,
                            'capture_index': None, 'recognized': None, 'confirmed': {},
                            'missing_required': [],
                            'calibration': {'status': 'unavailable' if mapping else 'not_configured',
                                            'id': None, 'reason': 'no_observation' if mapping else None}}
            snapshot.update(schema_version=1, capture_id=capture_id, vision_baseline='1201b74',
                            source=source.metadata(), reason=ending, window_seconds=WINDOW_SECONDS,
                            observation_only=True)
            path = output / f'dmi_{capture_id}.json'
            with self._lock:
                if cancelled.is_set():
                    raise CaptureCancelled('Capture cancelled')
                _write_json(path, snapshot)
                self._cancelled = None
            return CaptureResult(path, snapshot, picture)
        finally:
            with self._lock:
                if self._cancelled is cancelled:
                    self._cancelled = None


def main(argv=None):
    parser = argparse.ArgumentParser(description='Capture one V2 DMI screen')
    sources = parser.add_mutually_exclusive_group(required=True)
    sources.add_argument('--camera', type=int)
    sources.add_argument('--file')
    sources.add_argument('--bridge')
    parser.add_argument('--width', type=int)
    parser.add_argument('--height', type=int)
    parser.add_argument('--output-dir', required=True)
    parser.add_argument('--calibration')
    parser.add_argument('--reference')
    parser.add_argument('--origin-epoch')
    args = parser.parse_args(argv)
    kind = 'camera' if args.camera is not None else 'file' if args.file is not None else 'bridge'
    try:
        source = Source(kind, getattr(args, kind), args.width, args.height)
        paths = (args.calibration, args.reference, args.origin_epoch)
        mapping = Mapping(*paths) if any(value is not None for value in paths) else None
        result = CaptureRunner().run(source, args.output_dir, mapping=mapping)
    except (OSError, ValueError) as exc:
        parser.exit(2, f'{exc}\n')
    except KeyboardInterrupt:
        return 130
    print(result.path)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
