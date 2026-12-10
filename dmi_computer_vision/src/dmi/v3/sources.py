"""One recorded decoder or the shared bounded camera/bridge owner."""

from contextlib import contextmanager, closing
from dataclasses import dataclass
import math
from pathlib import Path
from time import monotonic
from urllib.error import URLError
from urllib.parse import urlparse

import cv2

from dmi_robot_master.integration.shared.acquisition.camera import RemoteCamera
from ..shared.io.camera import LatestCamera
from .capture import SourceFrame


@dataclass(frozen=True)
class Source:
    kind: str
    address: str | int
    width: int | None = None
    height: int | None = None

    def __post_init__(self):
        if self.kind == "camera":
            if type(self.address) is not int or self.address < 0:
                raise ValueError("Supply a nonnegative camera index")
            if (self.width is None) != (self.height is None) or any(
                n is not None and (type(n) is not int or n <= 0) for n in (self.width, self.height)
            ):
                raise ValueError("Supply both positive camera dimensions or neither")
        elif self.kind in {"file", "bridge"}:
            if not isinstance(self.address, str) or not self.address.strip() or self.width is not None or self.height is not None:
                raise ValueError("Supply a file or bridge address without camera dimensions")
            if self.kind == "bridge":
                parsed = urlparse(self.address)
                if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.path != "/frame.jpg":
                    raise ValueError("Use the existing HTTP(S) /frame.jpg bridge")
        else:
            raise ValueError("Use a file, camera or bridge source")

    def metadata(self):
        if self.kind == "file":
            return {"kind": "recorded_replay", "path": str(Path(self.address).expanduser().resolve()),
                    "timestamp_basis": "video_presentation_time"}
        if self.kind == "camera":
            return {"kind": "local_camera", "index": self.address, "requested_size": [self.width, self.height],
                    "timestamp_basis": "local_receipt"}
        return {"kind": "remote_bridge", "url": self.address, "timestamp_basis": "bridge_age_adjusted_receipt"}

    def calibration_source_id(self) -> str:
        address = Path(self.address).expanduser().resolve() if self.kind == "file" else self.address
        return f"{self.kind}:{address}"


class RecordedFrames:
    """Sequential presentation-time selection with one grabbed frame of lookahead."""

    def __init__(self, path, *, expected=None):
        self.video = cv2.VideoCapture(str(path), cv2.CAP_FFMPEG)
        self.index = -1
        self.timestamp = -1.0
        self.origin = expected.get("first_presentation_seconds") if expected else None
        self.pending = False
        try:
            if not self.video.isOpened():
                raise ValueError(f"Could not open {path}")
            if expected is not None:
                width, height, fps = (self.video.get(key) for key in
                                      (cv2.CAP_PROP_FRAME_WIDTH, cv2.CAP_PROP_FRAME_HEIGHT, cv2.CAP_PROP_FPS))
                if (width, height, fps) != (expected["width"], expected["height"], expected["native_fps"]):
                    raise ValueError("Recording frame basis differs from the frozen selection")
        except BaseException:
            self.close()
            raise

    def read_at(self, earliest, end, deadline, stop):
        while monotonic() < deadline and not stop.is_set():
            if not self.pending:
                if not self.video.grab():
                    raise EOFError("Recording ended")
                self.index += 1
                pts = self.video.get(cv2.CAP_PROP_POS_MSEC) / 1000
                if self.origin is None:
                    self.origin = pts
                pts -= self.origin
                if not math.isfinite(pts) or pts < 0 or pts <= self.timestamp:
                    raise ValueError(f"Invalid presentation timestamp at frame {self.index}")
                self.timestamp, self.pending = pts, True
            if self.timestamp >= end:
                return None
            self.pending = False
            if self.timestamp >= earliest and monotonic() < deadline and not stop.is_set():
                ok, image = self.video.retrieve()
                if not ok:
                    raise ValueError(f"Could not retrieve frame {self.index}")
                return SourceFrame(self.index, self.timestamp, image)
        return None

    def close(self):
        self.video.release()


class LiveFrames:
    def __init__(self, camera, started_at):
        self.camera, self.started_at = camera, started_at

    def read_at(self, earliest, end, deadline, stop):
        while not stop.is_set() and (remaining := deadline - monotonic()) > 0:
            self.camera.timeout = min(remaining, 0.15)
            try:
                packet = self.camera.read()
            except TimeoutError:
                continue
            except URLError as error:
                if isinstance(error.reason, TimeoutError):
                    continue
                raise
            except RuntimeError as error:
                if "timed out waiting" in str(error) or "stopped producing new captures" in str(error):
                    continue
                raise
            age = getattr(packet, "remote_capture_age_seconds", 0) + getattr(packet, "transport_round_trip_seconds", 0)
            timestamp = packet.received_at - self.started_at - age
            if earliest <= timestamp < end:
                return SourceFrame(packet.capture_index, timestamp, packet.image)
        return None


@contextmanager
def open_frames(source: Source, started_at: float):
    if source.kind == "file":
        with closing(RecordedFrames(Path(source.address).expanduser().resolve())) as recording:
            yield recording
    elif source.kind == "bridge":
        with RemoteCamera(source.address, timeout=0.15, request_fps=10) as camera:
            yield LiveFrames(camera, started_at)
    else:
        camera = LatestCamera(source.address, width=source.width, height=source.height, timeout=0.15)
        try:
            with camera:
                yield LiveFrames(camera, started_at)
        finally:
            # The shared backend owns the device until native read/open returns.
            # Keep this capture's ownership in that case, even after publication.
            if camera._thread is not None and camera._thread.is_alive():
                camera._thread.join()
