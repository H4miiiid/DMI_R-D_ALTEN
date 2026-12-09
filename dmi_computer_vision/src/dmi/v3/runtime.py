"""Public observation runtime used by the V3 connector and standalone CLI."""

from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
import sys
from threading import Event, Lock
from time import monotonic

import cv2
import numpy as np

from .adapters import V3_CHECKPOINT_SHA256, load_v3_detector
from .capture import CaptureAnalyzer, CaptureBusy, CaptureCancelled, CaptureRunner
from .observations import Box, Monitor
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


class VisionRuntime:
    """Warm the models once, reuse them across captures, and own their teardown."""

    def __init__(self, config: RuntimeConfig):
        self.config = config
        self._runner = CaptureRunner(sense_calibration_path=config.sense_calibration)
        self._access = Lock()
        self._detector = self._recognizer = None

    @property
    def ready(self):
        recognizer = self._recognizer
        return (self._detector is not None and recognizer is not None
                and recognizer.ocr.process.poll() is None)

    def prepare(self):
        with self._access:
            if not self._runner.wait_idle(0):
                raise CaptureBusy("La sorgente precedente e' ancora in chiusura.")
            if self._detector is None:
                detector = load_v3_detector(self.config.detector)
                try:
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
                    worker.read_crops([np.full((48, 96), 255, dtype=np.uint8)], multiline=[False])
                except BaseException:
                    worker.close()
                    raise
                self._recognizer = CropRecognizer(worker, templates)

    def run(self, source: Source, output: Path, *, monitor: Monitor, cancel_event: Event | None = None,
            preview: bool = True, started_at: float | None = None):
        started = monotonic() if started_at is None else started_at
        if not self._access.acquire(blocking=False):
            raise CaptureBusy("Il motore V3 e' occupato.")
        try:
            if cancel_event is not None and cancel_event.is_set():
                raise CaptureCancelled("Capture cancelled before sampling")
            if not self.ready:
                raise RuntimeError("Preparare i modelli V3 prima di Avvia.")
            detector, recognizer = self._detector, self._recognizer
            if self.config.enrollment_directory is not None:
                templates = IconMatcher(enrollment_directory=self.config.enrollment_directory)
                recognizer = CropRecognizer(recognizer.ocr, templates)
            analyzer = CaptureAnalyzer(detector, recognizer, monitor, exclusions=self.config.title_exclusions)
            output.mkdir(parents=True, exist_ok=True)
            result = self._runner.run(lambda: open_frames(source, started), lambda: nullcontext(analyzer), output,
                                      monitor=monitor, source_metadata=source.metadata(),
                                      detector_metadata={"name": "YOLO26n", "sha256": V3_CHECKPOINT_SHA256,
                                                         "settings": {**detector.options, "threads": 1,
                                                                      "opencv_threads": cv2.getNumThreads()}},
                                      seed=self.config.seed, paced=True, cancel_event=cancel_event, preview=preview,
                                      started_at=started)
            if recognizer.icons.enrollment_errors:
                result.diagnostics["icon_enrollment_errors"] = recognizer.icons.enrollment_errors
            return result
        finally:
            self._access.release()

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
