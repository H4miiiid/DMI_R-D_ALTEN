"""Write original-resolution annotations with original presentation times."""

from fractions import Fraction
from pathlib import Path

import numpy as np

TIME_BASE = Fraction(1, 1_000_000)


class AnnotatedVideo:
    def __init__(self, path: Path, size: tuple[int, int], fps: float):
        import av

        self.av = av
        self.container = av.open(str(path), "w")
        try:
            self.stream = self.container.add_stream("libx264", rate=Fraction(fps).limit_denominator(100_000),
                                                   options={"preset": "veryfast", "threads": "1"})
            self.stream.width, self.stream.height = size
            self.stream.pix_fmt = "yuv420p" if all(value % 2 == 0 for value in size) else "yuv444p"
            self.stream.codec_context.time_base = TIME_BASE
            self.stream.time_base = TIME_BASE
            self.stream.codec_context.max_b_frames = 0
        except BaseException:
            self.container.close()
            raise

    def write(self, image: np.ndarray, timestamp: float) -> None:
        frame = self.av.VideoFrame.from_ndarray(image, format="bgr24")
        frame.pts = round(timestamp / TIME_BASE)
        frame.time_base = TIME_BASE
        self.container.mux(self.stream.encode(frame))

    def close(self) -> None:
        try:
            self.container.mux(self.stream.encode())
        finally:
            self.container.close()
