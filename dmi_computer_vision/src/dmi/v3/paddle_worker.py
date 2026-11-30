"""Run the pinned PaddleOCR environment through one request at a time on local pipes."""

from contextlib import suppress
from dataclasses import asdict
import json
import os
from pathlib import Path
import select
import struct
import subprocess
import sys
from time import monotonic, perf_counter

import numpy as np

from .observations import TextRegion

FRAME = struct.Struct("!II")
LENGTH = struct.Struct("!I")
MAX_RESPONSE = 8 * 1024 * 1024


class PaddleWorker:
    def __init__(self, python: Path, pair: str, model_root: Path):
        self.process = subprocess.Popen(
            [str(python.absolute()), "-m", __name__, pair, str(model_root.resolve())],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0,
        )
        self.last_seconds: dict[str, float] = {}
        os.set_blocking(self.process.stdin.fileno(), False)
        os.set_blocking(self.process.stdout.fileno(), False)
        try:
            if self._response(monotonic() + 120) != {"ready": True}:
                raise RuntimeError("PaddleOCR worker failed to initialize")
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _wait(fd: int, deadline: float, *, writing: bool = False) -> None:
        remaining = max(0, deadline - monotonic())
        readers, writers, _ = select.select([] if writing else [fd], [fd] if writing else [], [], remaining)
        if not (writers if writing else readers):
            raise TimeoutError("PaddleOCR worker exceeded its response deadline")

    def _write(self, data: memoryview, deadline: float) -> None:
        fd = self.process.stdin.fileno()
        while data:
            self._wait(fd, deadline, writing=True)
            data = data[os.write(fd, data):]

    def _read(self, size: int, deadline: float) -> bytes:
        fd = self.process.stdout.fileno()
        data = bytearray()
        while len(data) < size:
            self._wait(fd, deadline)
            chunk = os.read(fd, size - len(data))
            if not chunk:
                raise RuntimeError("PaddleOCR worker closed its output early")
            data.extend(chunk)
        return bytes(data)

    def _response(self, deadline: float) -> dict:
        size, = LENGTH.unpack(self._read(LENGTH.size, deadline))
        if not 0 < size <= MAX_RESPONSE:
            raise ValueError("Invalid PaddleOCR worker response size")
        return json.loads(self._read(size, deadline))

    def read(self, frame: np.ndarray) -> list[TextRegion]:
        started = monotonic()
        deadline = started + 30
        height, width, channels = frame.shape
        if channels != 3 or frame.dtype != np.uint8:
            raise ValueError("PaddleOCR worker requires an unsigned 8-bit BGR frame")
        self._write(memoryview(FRAME.pack(height, width)), deadline)
        self._write(memoryview(np.ascontiguousarray(frame)).cast("B"), deadline)
        result = self._response(deadline)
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


def _serve(pair: str, root: Path) -> None:
    # Keep Python and native Paddle diagnostic output out of the response channel.
    with os.fdopen(os.dup(1), "wb") as response:
        os.dup2(2, 1)
        import cv2

        from .adapters import PaddleOCRAdapter

        cv2.setNumThreads(1)
        adapter = PaddleOCRAdapter(pair, root)

        def send(payload: dict) -> None:
            data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
            response.write(LENGTH.pack(len(data)))
            response.write(data)
            response.flush()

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
