"""Local CPU adapters. Model files must already exist in the isolated cache."""

from collections import defaultdict
import csv
import io
import os
from pathlib import Path
import subprocess

import cv2
import numpy as np

from .inventory import sha256
from .observations import DetectionFrame, Element, ImageTransform, TextRegion

V3_CHECKPOINT = Path("outputs/v3_preflight/models/best_yolo26n.pt")
V3_CHECKPOINT_SHA256 = "65133d0c7667e1b20bf3dee7fd1a996491cdefb0fb311953a3eb806e45d8cd17"
V3_CLASSES = {0: "box", 1: "button", 2: "input field", 3: "title"}

OMNIPARSER_REVISION = "8d0c5eed43237dc304d8ae6f1c7a04a168854894"
OMNIPARSER_SHA256 = "dab3d4351ad00b035db829909a4db98354d5a90f6990e4ac00222a9a95d4bf57"
PADDLE_PAIRS = {
    "PP-OCRv6 Tiny": ("PP-OCRv6_tiny_det", "PP-OCRv6_tiny_rec"),
    "PP-OCRv5 Mobile": ("PP-OCRv5_mobile_det", "PP-OCRv5_mobile_rec"),
}


def letterbox(frame: np.ndarray, size: int) -> tuple[np.ndarray, ImageTransform]:
    height, width = frame.shape[:2]
    scale = min(size / width, size / height)
    w, h = max(1, round(width * scale)), max(1, round(height * scale))
    left, top = (size - w) // 2, (size - h) // 2
    canvas = np.full((size, size, 3), 114, dtype=np.uint8)
    canvas[top:top + h, left:left + w] = cv2.resize(frame, (w, h))
    return canvas, ImageTransform(w / width, h / height, left, top)


class UltralyticsDetector:
    def __init__(self, path: Path, digest: str, *, kinds: dict[str, str] | None = None,
                 image_size: int = 640, confidence: float = 0.20, iou: float = 0.45,
                 nms: bool | None = None, quantize: int | None = None):
        if not path.is_file():
            raise ValueError(f"Missing detector weights: {path}")
        actual_digest = sha256(path)
        if actual_digest != digest:
            raise ValueError(f"Detector weights hash mismatch for {path}: expected {digest}, got {actual_digest}")
        if image_size <= 0 or image_size % 32:
            raise ValueError("Input size must be a positive multiple of 32")
        import torch
        from ultralytics import YOLO, settings

        settings.update({"sync": False})
        torch.set_num_threads(1)
        self.model = YOLO(str(path.resolve()), task="detect")
        self.classes = dict(self.model.names)
        self.kinds = dict(kinds or {})
        if self.kinds.keys() - set(self.classes.values()):
            raise ValueError("Class mapping refers to an absent native class")
        self.options = dict(device="cpu", imgsz=image_size, rect=False, conf=confidence,
                            iou=iou, max_det=300, verbose=False, save=False, augment=False)
        if quantize is None:
            self.options["half"] = False
        else:
            self.options["quantize"] = quantize
        if nms is not None:
            self.options["nms"] = nms
        self.image_size = image_size

    def detect(self, frame: np.ndarray) -> list[Element]:
        return list(self.detect_frame(frame).predictions)

    def detect_frame(self, frame: np.ndarray) -> DetectionFrame:
        """Return native predictions with the actual model-raster transform."""
        image, transform = letterbox(frame, self.image_size)
        height, width = frame.shape[:2]
        prediction, = self.model.predict(image, **self.options)
        output = []
        for xyxy, score, class_id in zip(prediction.boxes.xyxy.tolist(),
                                         prediction.boxes.conf.tolist(),
                                         prediction.boxes.cls.tolist()):
            native = self.classes[int(class_id)]
            box = transform.to_original(tuple(xyxy), (width, height))
            if box is not None:
                output.append(Element(box, native, self.kinds.get(native, "unknown"), score))
        return DetectionFrame((width, height), transform, tuple(output))

    def close(self) -> None:
        self.model = None


def load_v3_detector(path: Path | None = None) -> UltralyticsDetector:
    """Load the pinned DMI checkpoint with the accepted CPU replay settings."""
    # This detector uses only verified local weights. Disable Ultralytics'
    # import-time connectivity probe using its supported offline setting.
    os.environ.setdefault("YOLO_OFFLINE", "true")
    detector = UltralyticsDetector(
        V3_CHECKPOINT if path is None else path, V3_CHECKPOINT_SHA256, nms=True, quantize=32,
        kinds={"box": "box", "button": "button", "input field": "field", "title": "title"},
    )
    if detector.classes != V3_CLASSES:
        detector.close()
        raise ValueError(f"Unexpected V3 class map: {detector.classes}")

    import torch

    def set_inference_threads(_predictor) -> None:
        # Ultralytics resets CPU thread count when it initializes the predictor.
        if torch.get_num_threads() != 1:
            torch.set_num_threads(1)

    detector.model.add_callback("on_predict_start", set_inference_threads)
    return detector


class TesseractOCR:
    """Existing English Tesseract assets with general sparse-text segmentation."""

    def __init__(self, executable: Path, tessdata: Path, digest: str):
        if not (tessdata / "eng.traineddata").is_file() or sha256(
                tessdata / "eng.traineddata") != digest:
            raise ValueError("Missing or hash-mismatched English Tesseract data")
        self.command = [str(executable.resolve()), "stdin", "stdout", "--tessdata-dir",
                        str(tessdata.resolve()), "-l", "eng", "--psm", "11", "tsv"]

    def read(self, frame: np.ndarray) -> list[TextRegion]:
        ok, data = cv2.imencode(".png", frame)
        if not ok:
            raise ValueError("Could not encode image for Tesseract")
        result = subprocess.run(self.command, input=data.tobytes(), capture_output=True,
                                timeout=5, check=True, env=self.environment)
        return tesseract_regions(result.stdout.decode())

    @property
    def environment(self) -> dict:
        import os
        return {**os.environ, "OMP_THREAD_LIMIT": "1"}

    def close(self) -> None:
        pass


def _union(boxes: list[tuple]) -> tuple:
    return (min(box[0] for box in boxes), min(box[1] for box in boxes),
            max(box[2] for box in boxes), max(box[3] for box in boxes))


def tesseract_regions(tsv: str) -> list[TextRegion]:
    lines = defaultdict(list)
    for row in csv.DictReader(io.StringIO(tsv), delimiter="\t"):
        if row["level"] != "5" or not row["text"].strip():
            continue
        x, y, w, h = (int(row[key]) for key in ("left", "top", "width", "height"))
        key = tuple(row[name] for name in ("page_num", "block_num", "par_num", "line_num"))
        lines[key].append(((x, y, x + w, y + h), row["text"], float(row["conf"])))
    return [TextRegion(_union([word[0] for word in words]), " ".join(word[1] for word in words),
                       min(word[2] for word in words) / 100)
            for words in lines.values()]


class PaddleOCRAdapter:
    def __init__(self, pair: str, model_root: Path):
        import os

        det, rec = PADDLE_PAIRS[pair]
        paths = [model_root / name for name in (det, rec)]
        for path in paths:
            if not all((path / name).is_file() for name in (
                    "inference.yml", "inference.json", "inference.pdiparams")):
                raise ValueError(f"Missing local Paddle inference files in {path}")
        os.environ["PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK"] = "True"
        from paddleocr import PaddleOCR

        self.pipeline = PaddleOCR(
            text_detection_model_name=det, text_detection_model_dir=str(paths[0]),
            text_recognition_model_name=rec, text_recognition_model_dir=str(paths[1]),
            use_doc_orientation_classify=False, use_doc_unwarping=False,
            use_textline_orientation=False, device="cpu", cpu_threads=1,
            enable_mkldnn=False, enable_hpi=False, precision="fp32",
            text_det_limit_side_len=1536, text_det_limit_type="max",
            text_det_thresh=0.3, text_det_box_thresh=0.6, text_det_unclip_ratio=1.5,
            text_rec_score_thresh=0.0,
        )

    def read(self, frame: np.ndarray) -> list[TextRegion]:
        result, = self.pipeline.predict(frame)
        return [TextRegion(tuple(map(float, box)), str(text), float(score))
                for box, text, score in zip(result["rec_boxes"], result["rec_texts"],
                                            result["rec_scores"], strict=True)]

    def close(self) -> None:
        self.pipeline = None
