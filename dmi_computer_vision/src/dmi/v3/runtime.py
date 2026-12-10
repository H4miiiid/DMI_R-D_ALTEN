"""Public observation runtime used by the V3 connector and standalone CLI."""

from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
import sqlite3
import sys
from threading import Event, Lock
from time import monotonic

import cv2
import numpy as np

from .adapters import V3_CHECKPOINT_SHA256, load_v3_detector
from .calibration_store import CalibrationSetup, CalibrationStore, DEFAULT_ALIGNMENT_CHANGE_MM, alignment_threshold
from .capture import CaptureAnalyzer, CaptureBusy, CaptureCancelled, CaptureRunner
from .icon_review import IconReview, monitor_scope
from .monitor_profiles import DEFAULT_PROFILE_DATABASE, LEGACY_MONITORS, MonitorProfiles, monitor_name
from .observations import Box
from .paddle_worker import PaddleCropWorker
from .projection import DEFAULT_SENSE_CALIBRATION
from .recognition import CropRecognizer, IconMatcher
from .sources import Source, open_frames


@dataclass(frozen=True)
class RuntimeConfig:
    detector: Path
    ocr_python: Path | None
    ocr_models: Path
    sense_calibration: Path = DEFAULT_SENSE_CALIBRATION
    seed: int = 13
    title_exclusions: tuple[Box, ...] = ()
    # Approved native PNG crops, grouped under neutral/, yellow/ and red/.
    enrollment_directory: Path | None = None
    profile_database: Path = DEFAULT_PROFILE_DATABASE
    calibration_setup: CalibrationSetup | None = None
    alignment_change_threshold_mm: float = DEFAULT_ALIGNMENT_CHANGE_MM
    legacy_sense_fixed_setup: bool = False
    icon_library_directory: Path | None = None

    def __post_init__(self):
        alignment_threshold(self.alignment_change_threshold_mm)
        if type(self.legacy_sense_fixed_setup) is not bool:
            raise ValueError("legacy_sense_fixed_setup must be a boolean")


class VisionRuntime:
    """Warm the models once, reuse them across captures, and own their teardown."""

    def __init__(self, config: RuntimeConfig):
        self.config = config
        self._runner = CaptureRunner(sense_calibration_path=config.sense_calibration
                                     if config.legacy_sense_fixed_setup else None)
        self._access = Lock()
        self._detector = self._recognizer = None

    @property
    def ready(self):
        recognizer = self._recognizer
        return (self._detector is not None and recognizer is not None
                and recognizer.ocr.process.poll() is None)

    def prepare(self, *, warmup=True):
        """Load the models, optionally warming inference before a timed capture."""
        with self._access:
            if not self._runner.wait_idle(0):
                raise CaptureBusy("La sorgente precedente e' ancora in chiusura.")
            if self._detector is None:
                detector = load_v3_detector(self.config.detector)
                try:
                    if warmup:
                        detector.detect_frame(np.zeros((480, 640, 3), dtype=np.uint8))
                except BaseException:
                    detector.close()
                    raise
                self._detector = detector
            if not self.ready:
                if self._recognizer is not None:
                    self._recognizer.close()
                    self._recognizer = None
                templates = IconMatcher()
                python = self.config.ocr_python or Path(sys.executable)
                worker = PaddleCropWorker(python, self.config.ocr_models)
                try:
                    if warmup:
                        worker.read_crops([np.full((48, 96), 255, dtype=np.uint8)], multiline=[False])
                except BaseException:
                    worker.close()
                    raise
                self._recognizer = CropRecognizer(worker, templates)

    def run(self, source: Source, output: Path, *, monitor: str, cancel_event: Event | None = None,
            preview: bool = True, started_at: float | None = None):
        started = monotonic() if started_at is None else started_at
        if not self._access.acquire(blocking=False):
            raise CaptureBusy("Il motore V3 e' occupato.")
        try:
            if cancel_event is not None and cancel_event.is_set():
                raise CaptureCancelled("Capture cancelled before sampling")
            if not self.ready:
                raise RuntimeError("Preparare i modelli V3 prima di Avvia.")
            requested = monitor_name(monitor)
            monitor = requested.upper()
            profile = metadata = profile_error = calibration = None
            if monitor not in LEGACY_MONITORS:
                monitor = "GENERIC"
                try:
                    store = MonitorProfiles(self.config.profile_database)
                    profile = store.lookup(requested)
                    if profile is not None and profile.displays:
                        calibration = CalibrationStore(store).active(
                            profile, self.config.calibration_setup, source.calibration_source_id(),
                            self.config.alignment_change_threshold_mm)
                except (OSError, sqlite3.Error, TypeError, KeyError, ValueError) as error:
                    profile_error = str(error)
                metadata = {
                    "requested": requested,
                    "profile": ({"id": profile.id, "name": profile.name, "layout_revision": profile.layout_revision,
                                 "primary_display_id": profile.primary_display_id} if profile is not None else None),
                    "manual_layout": bool(profile and profile.displays),
                }
            scope = monitor_scope(requested, profile)
            analyzer = self._analyzer(monitor, profile, calibration)
            library_error = None
            if self.config.icon_library_directory is not None:
                try:
                    paths = IconReview(self.config.icon_library_directory).approved_paths(scope[0])
                    if paths:
                        recognizer = analyzer.recognizer
                        analyzer.recognizer = CropRecognizer(recognizer.ocr, recognizer.icons.with_approved(paths))
                except (OSError, sqlite3.Error) as error:
                    library_error = str(error)
            detector, recognizer = analyzer.detector, analyzer.recognizer
            output.mkdir(parents=True, exist_ok=True)
            result = self._runner.run(lambda: open_frames(source, started), lambda: nullcontext(analyzer), output,
                                      monitor=monitor, source_metadata=source.metadata(),
                                      detector_metadata={"name": "YOLO26n", "sha256": V3_CHECKPOINT_SHA256,
                                                         "settings": {**detector.options, "threads": 1,
                                                                      "opencv_threads": cv2.getNumThreads()}},
                                      seed=self.config.seed, paced=True, cancel_event=cancel_event, preview=preview,
                                      started_at=started, monitor_metadata=metadata, calibration=calibration)
            if recognizer.icons.enrollment_errors:
                result.diagnostics["icon_enrollment_errors"] = recognizer.icons.enrollment_errors
            if profile_error is not None:
                result.diagnostics["profile_error"] = profile_error
            if library_error is not None:
                result.diagnostics["icon_library_error"] = library_error
            result.diagnostics["icon_review_scope"] = scope
            result.diagnostics["enrolled_icon_names"] = [name for items in recognizer.icons.enrolled.values()
                                                         for name, _, _ in items]
            return result
        finally:
            self._access.release()

    def _analyzer(self, monitor, profile=None, calibration=None):
        recognizer = self._recognizer
        if self.config.enrollment_directory is not None:
            templates = IconMatcher(enrollment_directory=self.config.enrollment_directory)
            recognizer = CropRecognizer(recognizer.ocr, templates)
        return CaptureAnalyzer(self._detector, recognizer, monitor, exclusions=self.config.title_exclusions,
                               profile=profile, calibration=calibration)

    def analyze_image(self, image, *, profile=None):
        """Recognize a frozen native frame without opening or owning a capture source."""
        with self._access:
            if not self.ready:
                raise RuntimeError("Prepare the V3 models before analyzing an image")
            analyzer = self._analyzer("GENERIC", profile)
            return analyzer.analyze(image, monotonic() + 10, Event(), lambda _: None)

    def cancel(self):
        return self._runner.cancel()

    def close(self):
        self.cancel()
        with self._access:
            if not self._runner.wait_idle(1):
                raise CaptureBusy("Una chiamata nativa sta ancora usando la sorgente.")
            if self._recognizer is not None:
                self._recognizer.close()
                self._recognizer = None
            if self._detector is not None:
                self._detector.close()
                self._detector = None
