"""La sorgente dei fotogrammi del connettore DmiVision: la sezione `vision` di `connector.json` e le due sorgenti.

  * `camera`: la webcam con l'indice dato, letta con `LatestCamera` della libreria di visione (predefinito 1280x720);
  * `file`: un video letto in ciclo (per prove e dimostrazioni), al ritmo del video, con un lettore proprio.

Una sorgente ha `read()` (come `LatestCamera.read()`: un fotogramma con `image`, `capture_index`, `received_at`) e `close()`.
La libreria `dmi_computer_vision` (e OpenCV) si importano solo quando servono, cosi' questo file si legge anche senza.
"""

import threading
import time

from mdp_link import ConfigError

DEFAULT_WIDTH, DEFAULT_HEIGHT = 1280, 720  # FB85, OB-51 (provvisorio): solo per la camera
SOURCES = ("camera", "file")


def _whole(value):
    return isinstance(value, int) and not isinstance(value, bool)


def parse_section(section):
    """La sezione `vision` ({} o None = tutto predefinito) come dizionario completo; ConfigError se e' scritta male."""
    if section is None:
        section = {}
    if not isinstance(section, dict):
        raise ConfigError("section 'vision' must be a JSON object")
    source = section.get("source", "camera")
    if source not in SOURCES:
        raise ConfigError("section 'vision': 'source' must be one of %s (got %r)" % (", ".join(SOURCES), source))
    camera = section.get("camera", 0)
    if not _whole(camera) or camera < 0:
        raise ConfigError("section 'vision': 'camera' must be a non-negative integer (got %r)" % (camera,))
    path = section.get("file")
    if source == "file" and (not isinstance(path, str) or not path.strip()):
        raise ConfigError("section 'vision': source 'file' needs 'file', the path of a video")
    width, height = section.get("width"), section.get("height")
    if (width is None) != (height is None):
        raise ConfigError("section 'vision': give both 'width' and 'height', or neither")
    for key, value in (("width", width), ("height", height)):
        if value is not None and (not _whole(value) or value <= 0):
            raise ConfigError("section 'vision': '%s' must be a positive integer (got %r)" % (key, value))
    if width is None and source == "camera":
        width, height = DEFAULT_WIDTH, DEFAULT_HEIGHT
    return {"source": source, "camera": camera, "width": width, "height": height, "file": path if source == "file" else None}


def open_source(cfg):
    """La sorgente vera descritta da `parse_section`. Non aspetta che la camera si apra: l'errore esce alla prima lettura."""
    if cfg["source"] == "file":
        size = (cfg["width"], cfg["height"]) if cfg["width"] else None
        return VideoFileSource(cfg["file"], size=size)
    from dmi_computer_vision.src.dmi.io import camera as camera_module
    camera = camera_module.LatestCamera(cfg["camera"], width=cfg["width"], height=cfg["height"])
    camera.__enter__()
    return camera


class VideoFileSource:
    """Un video letto in ciclo, al ritmo dei suoi fotogrammi al secondo. `read()` come quella di `LatestCamera`."""

    def __init__(self, path, size=None):
        self.path = path
        self.size = size  # (larghezza, altezza) o None
        self._capture = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._index = 0
        self._period = 0.04
        self._next = None

    def _open(self):
        import cv2
        capture = cv2.VideoCapture(self.path)
        if not capture.isOpened():
            capture.release()
            raise RuntimeError("could not open video file %r" % (self.path,))
        fps = capture.get(cv2.CAP_PROP_FPS)
        if fps and fps == fps and 1.0 <= fps <= 240.0:
            self._period = 1.0 / fps
        self._capture = capture

    def read(self):
        import cv2
        from dmi_computer_vision.src.dmi.io.camera import CapturedFrame
        if self._stop.is_set():
            raise RuntimeError("video source is closed")
        with self._lock:
            if self._stop.is_set():
                raise RuntimeError("video source is closed")
            if self._capture is None:
                self._open()
            ok, frame = self._capture.read()
            if not ok or frame is None or frame.size == 0:  # fine del video: si ricomincia
                self._capture.set(cv2.CAP_PROP_POS_FRAMES, 0)
                ok, frame = self._capture.read()
                if not ok or frame is None or frame.size == 0:
                    raise RuntimeError("video file %r stopped delivering frames" % (self.path,))
        now = time.monotonic()
        if self._next is None:
            self._next = now
        delay = self._next - now
        self._next = self._next + self._period if delay > 0 else now + self._period
        if delay > 0 and self._stop.wait(delay):
            raise RuntimeError("video source is closed")
        if self.size is not None:
            frame = cv2.resize(frame, self.size, interpolation=cv2.INTER_AREA)
        index, self._index = self._index, self._index + 1
        return CapturedFrame(frame, index, time.monotonic())

    def close(self):
        self._stop.set()
        with self._lock:
            if self._capture is not None:
                self._capture.release()
                self._capture = None
