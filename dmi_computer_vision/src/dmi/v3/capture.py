"""One acquisition owner and one deadline for each V3 snapshot."""

from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from pathlib import Path
from queue import Empty, Queue
from random import Random
from shutil import rmtree
from threading import Event, Lock, Thread
from time import monotonic
from typing import Protocol
from uuid import uuid4

import cv2
import numpy as np

from .adapters import UltralyticsDetector
from .calibration_store import ManagedCalibration
from .monitor_profiles import MonitorProfile
from .observations import (TITLE_DISPLAY_COVERAGE, Box, DisplayScope, Element, ImageTransform, Monitor,
                           TitleDecision, _box_polygon, automatic_display_scopes, box_iou, display_scopes,
                           select_titles)
from .projection import SenseProjector
from .recognition import CropRecognizer, Reading, UnfamiliarIcon

CAPTURE_SECONDS = 5.0
INTERVAL_SECONDS = 0.5
INTERVALS = 10
POLL_SECONDS = 0.02
CLEANUP_SECONDS = 0.20


class CaptureCancelled(Exception):
    """The generation was cancelled before publication."""


class CaptureBusy(Exception):
    """The runner already has an acquisition owner."""


@dataclass(frozen=True)
class SamplingTarget:
    index: int
    target: float
    end: float


def sampling_targets(seed: int) -> tuple[SamplingTarget, ...]:
    rng = Random(seed)
    return tuple(SamplingTarget(index, (index + rng.random()) * INTERVAL_SECONDS,
                                (index + 1) * INTERVAL_SECONDS) for index in range(INTERVALS))


@dataclass(frozen=True)
class SourceFrame:
    frame_id: int
    source_seconds: float
    image: np.ndarray


class FrameSource(Protocol):
    def read_at(self, earliest: float, end: float, deadline: float, stop: Event) -> SourceFrame | None:
        """Return one new frame in [earliest, end), None for an empty slot, or raise EOFError."""
        ...


@dataclass(frozen=True)
class Analysis:
    scopes: tuple[DisplayScope, ...]
    readings: tuple[Reading, ...]
    title_decisions: tuple[TitleDecision, ...] = ()
    transform: ImageTransform | None = None
    display_geometry: dict[str, str] = field(default_factory=dict)
    timing_ms: dict[str, float] = field(default_factory=dict)
    title_proposals: dict[int, Element] = field(default_factory=dict)
    unfamiliar: dict[Element, UnfamiliarIcon] = field(default_factory=dict)
    alignment: dict[str, float | str] = field(default_factory=dict)


class Analyzer(Protocol):
    def analyze(self, image: np.ndarray, deadline: float, stop: Event,
                on_detection: Callable[[Analysis], None]) -> Analysis:
        ...


class CaptureAnalyzer:
    """Use the accepted detector, title arbitration and crop recognizer."""

    def __init__(self, detector: UltralyticsDetector, recognizer: CropRecognizer, monitor: Monitor,
                 *, exclusions: Sequence[Box] = (), profile: MonitorProfile | None = None,
                 calibration: ManagedCalibration | None = None):
        self.detector, self.recognizer, self.monitor = detector, recognizer, monitor
        self.exclusions = tuple(exclusions)
        self.profile = profile
        self.calibration = calibration
        self._previous_scopes: tuple[DisplayScope, ...] = ()
        self._confirmed_count = None

    def _scopes(self, image):
        if self.monitor != "GENERIC":
            return display_scopes(image, self.monitor)
        if self.profile is not None and self.profile.displays:
            height, width = image.shape[:2]
            return self.profile.native_scopes(width, height), {"path": "profile"}
        candidates = automatic_display_scopes(image)
        previous, self._previous_scopes = self._previous_scopes, candidates
        if candidates and len(previous) == len(candidates) and self._confirmed_count in (None, len(candidates)):
            def bounds(scope):
                x, y = zip(*scope.polygon)
                return min(x), min(y), max(x), max(y)

            if all(box_iou(bounds(a), bounds(b)) >= 0.90 for a, b in zip(previous, candidates, strict=True)):
                self._confirmed_count = len(candidates)
                return candidates, {"path": "automatic"}
        return (), {"path": "full_frame", "reason": "unconfirmed_geometry"}

    def analyze(self, image: np.ndarray, deadline: float, stop: Event,
                on_detection: Callable[[Analysis], None]) -> Analysis:
        started = monotonic()
        detection = self.detector.detect_frame(image)
        detected = monotonic()
        if detected >= deadline or stop.is_set():
            raise TimeoutError("Detector completed after the capture budget")
        scopes, diagnostics = self._scopes(image)
        generic = self.monitor == "GENERIC"
        selected = select_titles(detection.predictions, scopes, exclusions=self.exclusions,
                                 retain_unassigned=generic)
        contours = {scope.display_id: np.asarray(scope.polygon, dtype=np.float32) for scope in scopes}
        elements = []
        for element in selected.elements:
            if element.native_class != "title":
                polygon = _box_polygon(element.box)
                area = cv2.contourArea(polygon)
                matches = [scope for scope, contour in contours.items() if area > 0
                           and cv2.intersectConvexConvex(polygon, contour)[0] >= area * TITLE_DISPLAY_COVERAGE]
                element = replace(element, display_id=matches[0] if len(matches) == 1 else None)
            elements.append(element)
        analysis = Analysis(
            scopes, tuple(Reading(element, None, None, None, "pending") for element in elements),
            selected.decisions, detection.transform, diagnostics,
            {"detector": (detected - started) * 1000, "display_and_title": (monotonic() - detected) * 1000},
            {item.prediction_index: detection.predictions[item.prediction_index] for item in selected.decisions},
        )
        if self.calibration is not None and self.calibration.records:
            analysis = replace(analysis, alignment=self.calibration.observe(image))
        on_detection(analysis)
        if monotonic() >= deadline or stop.is_set():
            raise TimeoutError("No capture budget remains for crop recognition")
        recognized = self.recognizer.recognize(image, elements, scopes=scopes, deadline=deadline, stop=stop,
                                               allow_unassigned_titles=generic)
        return replace(analysis, readings=recognized.readings, unfamiliar=recognized.unfamiliar,
                       timing_ms={**analysis.timing_ms, "prepare": recognized.prepare_ms,
                                  "ocr": recognized.ocr_ms, "templates": recognized.templates_ms})


@dataclass(frozen=True)
class Sample:
    target: SamplingTarget
    frame_id: int
    source_seconds: float
    capture_offset_seconds: float
    frame_size: tuple[int, int]
    acquisition_ms: float
    analysis: Analysis | None = None
    detection_offset_seconds: float | None = None
    recognition_offset_seconds: float | None = None


@dataclass(frozen=True)
class CaptureEnd:
    reason: str
    offset_seconds: float
    failure: str | None = None


def _wait(stop: Event, delay: float) -> None:
    stop.wait(max(0.0, delay))


def _sample(source: FrameSource, analyzer: Analyzer, targets: tuple[SamplingTarget, ...],
            started: float, stop: Event, emit: Callable[[Sample], None], *, paced: bool,
            clock: Callable[[], float] = monotonic, wait: Callable[[Event, float], None] = _wait,
            on_preview: Callable[[np.ndarray], None] | None = None) -> CaptureEnd:
    deadline = started + CAPTURE_SECONDS
    last_frame = -1
    last_time = -1.0
    frame_size = None
    reason, failure = "source_interval_end", None
    for target in targets:
        if stop.is_set() or clock() >= deadline:
            return CaptureEnd("deadline", min(clock(), deadline) - started)
        if paced:
            wait(stop, started + target.target - clock())
        if stop.is_set() or clock() >= deadline:
            return CaptureEnd("deadline", min(clock(), deadline) - started)
        earliest = max(target.target, clock() - started) if paced else target.target
        if earliest >= target.end:
            continue
        read_started = clock()
        try:
            read_deadline = started + target.end if paced else deadline
            frame = source.read_at(earliest, target.end, read_deadline, stop)
        except EOFError:
            reason = "recording_ended"
            break
        except Exception as error:
            reason, failure = "source_error", f"{type(error).__name__}: {error}"
            break
        read_finished = clock()
        if stop.is_set() or read_finished >= deadline:
            return CaptureEnd("deadline", min(read_finished, deadline) - started)
        if frame is None:
            continue
        if not earliest <= frame.source_seconds < target.end:
            return CaptureEnd("source_error", clock() - started, "Frame timestamp was outside its sampling slot")
        if frame.frame_id <= last_frame or frame.source_seconds <= last_time:
            continue
        if paced:
            wait(stop, started + frame.source_seconds - clock())
        captured = clock()
        if stop.is_set() or captured >= deadline:
            return CaptureEnd("deadline", min(captured, deadline) - started)
        if paced and captured - started >= target.end:
            continue
        size = frame.image.shape[1], frame.image.shape[0]
        if frame_size is not None and size != frame_size:
            return CaptureEnd("source_changed", captured - started, "Native frame dimensions changed during capture")
        frame_size = size
        last_frame, last_time = frame.frame_id, frame.source_seconds
        sample = Sample(target, frame.frame_id, frame.source_seconds, captured - started,
                        size, (read_finished - read_started) * 1000)
        emit(sample)

        detection_offset = None

        def detected(analysis: Analysis) -> None:
            nonlocal detection_offset
            detected_at = clock()
            if not stop.is_set() and detected_at < deadline:
                detection_offset = detected_at - started
                emit(replace(sample, analysis=analysis, detection_offset_seconds=detection_offset))
                if on_preview is not None:
                    on_preview(frame.image)

        try:
            analysis = analyzer.analyze(frame.image, deadline, stop, detected)
        except TimeoutError as error:
            if stop.is_set() or clock() >= deadline:
                return CaptureEnd("deadline", min(clock(), deadline) - started)
            return CaptureEnd("analysis_error", clock() - started, f"TimeoutError: {error}")
        except Exception as error:
            return CaptureEnd("analysis_error", clock() - started, f"{type(error).__name__}: {error}")
        finished = clock()
        if stop.is_set() or finished >= deadline:
            return CaptureEnd("deadline", min(finished, deadline) - started)
        emit(replace(sample, analysis=analysis, detection_offset_seconds=detection_offset,
                     recognition_offset_seconds=finished - started))
    if paced and reason == "source_interval_end":
        wait(stop, deadline - clock())
        reason = "deadline"
    return CaptureEnd(reason, min(clock(), deadline) - started, failure)


@dataclass
class _Generation:
    stop: Event = field(default_factory=Event)
    cancelled: bool = False
    finished: bool = False
    thread: Thread | None = None


@dataclass(frozen=True)
class CaptureResult:
    path: Path
    snapshot: dict
    diagnostics: dict
    cleanup_ms: float
    reduction_ms: float
    serialization_ms: float
    wall_ms: float
    worker_released: bool
    preview: tuple[bytes, int, int] | None = None


class CaptureRunner:
    """Collect independently of native calls and serialize one result per Start."""

    def __init__(self, *, sense_calibration_path: str | Path | None = None):
        self._lock = Lock()
        self._generation: _Generation | None = None
        self._sense_calibration_path = sense_calibration_path
        self._sense_projector: SenseProjector | None = None

    def cancel(self) -> bool:
        with self._lock:
            job = self._generation
            if job is None or job.finished:
                return False
            job.cancelled = True
            job.stop.set()
            return True

    def wait_idle(self, timeout: float) -> bool:
        """Wait for the worker to release resources before closing borrowed models."""
        with self._lock:
            job = self._generation
        if job is None:
            return True
        if job.thread is None:
            return job.finished
        job.thread.join(timeout)
        return job.finished and not job.thread.is_alive()

    def run(self, source: Callable[[], AbstractContextManager[FrameSource]],
            analyzer: Callable[[], AbstractContextManager[Analyzer]], output_dir: Path, *,
            monitor: Monitor, source_metadata: dict, detector_metadata: dict, seed: int,
            paced: bool, cancel_event: Event | None = None, preview: bool = False,
            started_at: float | None = None, monitor_metadata: dict | None = None,
            calibration: ManagedCalibration | None = None) -> CaptureResult:
        from .snapshot import build_snapshot, stage_snapshot

        if monitor not in {"SENSE", "TWINS", "GENERIC"}:
            raise ValueError(f"Unsupported monitor type: {monitor}")
        output_dir = Path(output_dir)
        with self._lock:
            prior = self._generation
            if prior is not None and (not prior.finished or prior.thread and prior.thread.is_alive()):
                raise CaptureBusy("The previous capture still owns its resources")
            if cancel_event is not None and cancel_event.is_set():
                raise CaptureCancelled("Capture cancelled before sampling")
            job = self._generation = _Generation()
            started = monotonic() if started_at is None else started_at
        deadline = started + CAPTURE_SECONDS
        capture_id = uuid4().hex
        crop_directory = output_dir / f"dmi_{capture_id}_unfamiliar"
        published = False
        targets = sampling_targets(seed)
        # One acquisition, detection and recognition update per slot, plus end and cleanup events.
        updates: Queue[Sample | CaptureEnd] = Queue(maxsize=3 * INTERVALS + 2)
        samples: dict[int, Sample] = {}
        latest_image = None

        def remember_preview(image: np.ndarray) -> None:
            nonlocal latest_image
            latest_image = image

        def cancelled() -> bool:
            return job.cancelled or (cancel_event is not None and cancel_event.is_set())

        def work() -> None:
            phase = "source_error"
            try:
                with source() as frames:
                    phase = "analysis_error"
                    with analyzer() as model:
                        ending = _sample(frames, model, targets, started, job.stop, updates.put_nowait, paced=paced,
                                         on_preview=remember_preview if preview else None)
                        updates.put_nowait(ending)
            except Exception as error:
                updates.put_nowait(CaptureEnd(phase, monotonic() - started, f"{type(error).__name__}: {error}"))

        def accept(update: Sample | CaptureEnd) -> CaptureEnd | None:
            if isinstance(update, CaptureEnd):
                return update if update.offset_seconds <= CAPTURE_SECONDS else None
            samples[update.target.index] = update
            return None

        ending = None
        try:
            worker = Thread(target=work, name=f"v3-capture-{capture_id}", daemon=True)
            worker.start()
            job.thread = worker
            while not job.stop.is_set() and not cancelled() and (remaining := deadline - monotonic()) > 0:
                try:
                    ending = accept(updates.get(timeout=min(POLL_SECONDS, remaining)))
                except Empty:
                    if not worker.is_alive():
                        break
                if ending is not None:
                    break
            cleanup_started = monotonic()
            job.stop.set()
            worker.join(CLEANUP_SECONDS)
            while not updates.empty():
                ending = accept(updates.get_nowait()) or ending
            cleanup_ms = (monotonic() - cleanup_started) * 1000
            ending = ending or CaptureEnd("deadline", CAPTURE_SECONDS)
            if cancelled():
                raise CaptureCancelled("Capture cancelled before publication")
            reduction_started = monotonic()
            if monitor == "SENSE" and self._sense_calibration_path is not None and self._sense_projector is None:
                self._sense_projector = SenseProjector.load(self._sense_calibration_path)
            snapshot, diagnostics = build_snapshot(capture_id, monitor, source_metadata, detector_metadata,
                                                    seed, targets, samples, ending, paced=paced,
                                                    sense_projector=self._sense_projector,
                                                    crop_directory=crop_directory, monitor_metadata=monitor_metadata,
                                                    managed_calibration=calibration)
            path = output_dir / f"dmi_{capture_id}.json"
            serialization_started = monotonic()
            with stage_snapshot(path, snapshot) as staged:
                with self._lock:
                    if cancelled():
                        raise CaptureCancelled("Capture cancelled before publication")
                    staged.replace(path)
                    published = True
                    job.finished = True
            serialization_ms = (monotonic() - serialization_started) * 1000
            picture = None
            if latest_image is not None:
                from .preview import snapshot_preview

                try:
                    picture = snapshot_preview(latest_image, snapshot["elements"])
                except cv2.error:
                    pass  # A saved snapshot is still usable if JPEG encoding fails.
            return CaptureResult(path, snapshot, diagnostics, cleanup_ms,
                                 (serialization_started - reduction_started) * 1000,
                                 serialization_ms, (monotonic() - started) * 1000, not worker.is_alive(), picture)
        finally:
            if not published:
                rmtree(crop_directory, ignore_errors=True)
            job.stop.set()
            with self._lock:
                job.finished = True
                if self._generation is job and (job.thread is None or not job.thread.is_alive()):
                    self._generation = None
