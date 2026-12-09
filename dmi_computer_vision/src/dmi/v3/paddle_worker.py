"""Run the pinned PaddleOCR environment through one request at a time on local pipes."""

from contextlib import suppress
from dataclasses import asdict
import json
import os
from pathlib import Path
from threading import Event, Thread
import select
import struct
import subprocess
import sys
from time import monotonic, perf_counter

import numpy as np

from .inventory import sha256
from .observations import TextRegion

FRAME = struct.Struct("!II")
LENGTH = struct.Struct("!I")
MAX_RESPONSE = 8 * 1024 * 1024
MAX_CROP_LINES = 1200  # Four lines per detector box, at most 300 detections.
MAX_CROP_HEIGHT, MAX_CROP_WIDTH = 216, 1560
CROP_MODEL = "PP-OCRv6_tiny_rec"
CROP_BATCH_SIZE = 8
CROP_MODEL_SHA256 = {
    "inference.json": "b5b14770c7dcf092781e92f4278a2ae5f95048f08b4b8a04140e88cb2745f147",
    "inference.pdiparams": "bb2f8f54d1e25f28c71b6fa4fe23f5940e159cae27fbee96155c99f822156e57",
    "inference.yml": "66170210bad538e83fff3c4a3867e547d6bf20b50d64b20347c4b913f3034ea1",
}


class PaddleWorker:
    def __init__(self, python: Path, pair: str, model_root: Path):
        self.process = subprocess.Popen(
            [str(python.absolute()), "-m", __name__, pair, str(model_root.resolve())],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0,
        )
        self.last_seconds: dict[str, float] = {}
        self._blocking_pipes = os.name == "nt"
        if not self._blocking_pipes:
            os.set_blocking(self.process.stdin.fileno(), False)
            os.set_blocking(self.process.stdout.fileno(), False)
        try:
            deadline = monotonic() + 120
            if self._exchange(lambda: self._response(deadline), deadline) != {"ready": True}:
                raise RuntimeError("PaddleOCR worker failed to initialize")
        except BaseException:
            self.close()
            raise

    def _exchange(self, operation, deadline: float, stop: Event | None = None):
        if not self._blocking_pipes:
            return operation()
        # Windows select handles sockets only. The caller waits on the one
        # pipe transaction and terminates the child to unblock cancellation.
        done = Event()
        response = []

        def transact():
            try:
                response.append((operation(), None))
            except BaseException as error:
                response.append((None, error))
            finally:
                done.set()

        thread = Thread(target=transact, name="paddle-pipe-request", daemon=True)
        thread.start()
        while (stop is None or not stop.is_set()) and (remaining := deadline - monotonic()) > 0:
            if done.wait(min(remaining, 0.05)):
                value, error = response[0]
                if error is not None:
                    raise error
                return value
        self.process.kill()
        thread.join(0.20)
        raise TimeoutError("PaddleOCR request cancelled or exceeded its response deadline")

    @staticmethod
    def _wait(fd: int, deadline: float, *, writing: bool = False, stop: Event | None = None) -> None:
        while stop is None or not stop.is_set():
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            timeout = remaining if stop is None else min(0.05, remaining)
            readers, writers, _ = select.select([] if writing else [fd], [fd] if writing else [], [], timeout)
            if writers if writing else readers:
                return
        raise TimeoutError("PaddleOCR request cancelled or exceeded its response deadline")

    def _write(self, data: memoryview, deadline: float, stop: Event | None = None) -> None:
        fd = self.process.stdin.fileno()
        while data:
            if not self._blocking_pipes:
                self._wait(fd, deadline, writing=True, stop=stop)
            data = data[os.write(fd, data):]

    def _read(self, size: int, deadline: float, stop: Event | None = None) -> bytes:
        fd = self.process.stdout.fileno()
        data = bytearray()
        while len(data) < size:
            if not self._blocking_pipes:
                self._wait(fd, deadline, stop=stop)
            chunk = os.read(fd, size - len(data))
            if not chunk:
                raise RuntimeError("PaddleOCR worker closed its output early")
            data.extend(chunk)
        return bytes(data)

    def _response(self, deadline: float, stop: Event | None = None) -> dict:
        size, = LENGTH.unpack(self._read(LENGTH.size, deadline, stop))
        if not 0 < size <= MAX_RESPONSE:
            raise ValueError("Invalid PaddleOCR worker response size")
        return json.loads(self._read(size, deadline, stop))

    def read(self, frame: np.ndarray) -> list[TextRegion]:
        started = monotonic()
        deadline = started + 30
        height, width, channels = frame.shape
        if channels != 3 or frame.dtype != np.uint8:
            raise ValueError("PaddleOCR worker requires an unsigned 8-bit BGR frame")
        def request():
            self._write(memoryview(FRAME.pack(height, width)), deadline)
            self._write(memoryview(np.ascontiguousarray(frame)).cast("B"), deadline)
            return self._response(deadline)

        result = self._exchange(request, deadline)
        seconds = result["inference_seconds"]
        self.last_seconds = {"ocr_inference": seconds,
                             "ocr_transfer_overhead": max(0.0, monotonic() - started - seconds)}
        return [TextRegion(**{**item, "box": tuple(item["box"])}) for item in result["regions"]]

    def close(self) -> None:
        process = self.process
        with suppress(BrokenPipeError):
            process.stdin.close()
        process.stdout.close()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def _line_bounds(crop: np.ndarray, multiline: bool) -> list[tuple[int, int]]:
    height = crop.shape[0]
    if not multiline:
        return [(0, height)]
    rows = np.flatnonzero(np.count_nonzero(crop < 128, axis=1) > 1)
    groups = np.split(rows, np.flatnonzero(np.diff(rows) > 3) + 1)
    lines = [(int(band[0]), int(band[-1])) for band in groups if len(band) >= 8]
    if not 2 <= len(lines) <= 4:
        return [(0, height)]
    cuts = [0, *((a[1] + b[0] + 1) // 2 for a, b in zip(lines, lines[1:])), height]
    return list(zip(cuts, cuts[1:]))


class PaddleCropWorker(PaddleWorker):
    """One recognition-only PP-OCRv6 Tiny worker for prepared grayscale crops."""

    def __init__(self, python: Path, model_root: Path):
        for name, digest in CROP_MODEL_SHA256.items():
            path = model_root / CROP_MODEL / name
            if not path.is_file() or sha256(path) != digest:
                raise ValueError(f"Missing or hash-mismatched OCR model file: {path}")
        super().__init__(python, CROP_MODEL, model_root)

    def read_crops(self, crops: list[np.ndarray], *, multiline: list[bool], deadline: float | None = None,
                   stop: Event | None = None) -> list[list[TextRegion]]:
        if not crops:
            return []
        lines = []
        for index, (crop, split_lines) in enumerate(zip(crops, multiline, strict=True)):
            if crop.ndim != 2 or crop.dtype != np.uint8 or not crop.size:
                raise ValueError("Crop OCR requires nonempty uint8 grayscale images")
            for top, bottom in _line_bounds(crop, split_lines):
                lines.append((index, top, bottom, np.ascontiguousarray(crop[top:bottom])))
        if len(lines) > MAX_CROP_LINES or any(
            line.shape[0] > MAX_CROP_HEIGHT or line.shape[1] > MAX_CROP_WIDTH for _, _, _, line in lines
        ):
            raise ValueError("Crop OCR request exceeds the supported batch dimensions")
        deadline = monotonic() + 30 if deadline is None else deadline
        if monotonic() >= deadline or (stop is not None and stop.is_set()):
            raise TimeoutError("PaddleOCR request has no remaining capture budget")
        def request():
            self._write(memoryview(LENGTH.pack(len(lines))), deadline, stop)
            for _, _, _, image in lines:
                self._write(memoryview(FRAME.pack(*image.shape)), deadline, stop)
                self._write(memoryview(image).cast("B"), deadline, stop)
            return self._response(deadline, stop)

        try:
            result = self._exchange(request, deadline, stop)
        except TimeoutError:
            # An interrupted request leaves the stream out of sync. Retire this worker.
            self.process.kill()
            self.close()
            raise
        readings = [[] for _ in crops]
        for (index, top, bottom, image), (text, confidence) in zip(lines, result["lines"], strict=True):
            if text.strip():
                readings[index].append(TextRegion((0, top, image.shape[1], bottom), text, confidence))
        return readings


def _serve_crops(root: Path, send) -> None:
    import cv2

    os.environ["PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK"] = "True"
    from paddleocr import TextRecognition

    model = TextRecognition(model_name=CROP_MODEL, model_dir=str(root / CROP_MODEL), device="cpu",
                            cpu_threads=1, enable_mkldnn=False, enable_hpi=False, precision="fp32")
    send({"ready": True})
    while header := sys.stdin.buffer.read(LENGTH.size):
        count, = LENGTH.unpack(header)
        if not 0 < count <= MAX_CROP_LINES:
            raise ValueError("Invalid crop OCR batch size")
        images = []
        for _ in range(count):
            height, width = FRAME.unpack(sys.stdin.buffer.read(FRAME.size))
            if not (0 < height <= MAX_CROP_HEIGHT and 0 < width <= MAX_CROP_WIDTH):
                raise ValueError("Invalid crop OCR dimensions")
            pixels = sys.stdin.buffer.read(height * width)
            gray = np.frombuffer(pixels, dtype=np.uint8).reshape(height, width)
            images.append(cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR))
        results = model.predict(images, batch_size=CROP_BATCH_SIZE)
        send({"lines": [(row["rec_text"], float(row["rec_score"])) for row in results]})


def _serve(pair: str, root: Path) -> None:
    # Keep Python and native Paddle diagnostic output out of the response channel.
    with os.fdopen(os.dup(1), "wb") as response:
        os.dup2(2, 1)
        import cv2

        cv2.setNumThreads(1)

        def send(payload: dict) -> None:
            data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
            response.write(LENGTH.pack(len(data)))
            response.write(data)
            response.flush()

        if pair == CROP_MODEL:
            _serve_crops(root, send)
            return

        from .adapters import PaddleOCRAdapter

        adapter = PaddleOCRAdapter(pair, root)
        try:
            send({"ready": True})
            while header := sys.stdin.buffer.read(FRAME.size):
                height, width = FRAME.unpack(header)
                pixels = sys.stdin.buffer.read(height * width * 3)
                frame = np.frombuffer(pixels, dtype=np.uint8).reshape(height, width, 3)
                started = perf_counter()
                regions = adapter.read(frame)
                send({"inference_seconds": perf_counter() - started,
                      "regions": [asdict(region) for region in regions]})
        finally:
            adapter.close()


if __name__ == "__main__":
    _serve(sys.argv[1], Path(sys.argv[2]))
