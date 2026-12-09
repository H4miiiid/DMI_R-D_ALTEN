"""Inference for the pinned PP-OCRv6 Tiny recognition export."""

from math import ceil

import cv2
import numpy as np
import yaml


class PaddleTextRecognizer:
    def __init__(self, model_dir, batch_size):
        from paddle import inference

        with (model_dir / "inference.yml").open(encoding="utf-8") as stream:
            metadata = yaml.safe_load(stream)
        resize = next(op["RecResizeImg"] for op in metadata["PreProcess"]["transform_ops"]
                      if "RecResizeImg" in op)
        channels, self.height, self.min_width = resize["image_shape"]
        decode = metadata["PostProcess"]
        if channels != 3 or decode["name"] != "CTCLabelDecode":
            raise ValueError("Unsupported PP-OCRv6 Tiny recognition export")
        # CTC index zero is blank. PaddleOCR appends a space to this vocabulary.
        self.characters = ["", *decode["character_dict"], " "]
        self.batch_size = batch_size

        config = inference.Config(str(model_dir / "inference.json"), str(model_dir / "inference.pdiparams"))
        config.disable_gpu()
        config.disable_mkldnn()
        config.set_cpu_math_library_num_threads(1)
        config.enable_new_ir()
        config.enable_new_executor()
        config.set_optimization_level(3)
        config.enable_memory_optim()
        config.disable_glog_info()
        self.predictor = inference.create_predictor(config)
        input_name, = self.predictor.get_input_names()
        output_name, = self.predictor.get_output_names()
        self.input = self.predictor.get_input_handle(input_name)
        self.output = self.predictor.get_output_handle(output_name)

    def read(self, images):
        readings = []
        for offset in range(0, len(images), self.batch_size):
            batch = self._prepare(images[offset:offset + self.batch_size])
            self.input.reshape(batch.shape)
            self.input.copy_from_cpu(batch)
            self.predictor.run()
            scores = self.output.copy_to_cpu()
            if scores.shape[-1] != len(self.characters):
                raise ValueError("The Paddle predictor output does not match the CTC vocabulary")
            for ids, confidence in zip(scores.argmax(axis=-1), scores.max(axis=-1), strict=True):
                # Drop adjacent duplicate tokens before removing blanks.
                selected = ids != 0
                selected[1:] &= ids[1:] != ids[:-1]
                text = "".join(self.characters[index] for index in ids[selected])
                readings.append((text, float(confidence[selected].mean()) if text else 0.0))
        return readings

    def _prepare(self, images):
        # Match the recognition pipeline's dynamic width and its 3200 px cap.
        ratios = [image.shape[1] / image.shape[0] for image in images]
        padded_widths = [min(3200, int(self.height * max(self.min_width / self.height, ratio)))
                         for ratio in ratios]
        batch = np.zeros((len(images), 3, self.height, max(padded_widths)), dtype=np.float32)
        for i, (image, ratio, padded_width) in enumerate(zip(images, ratios, padded_widths, strict=True)):
            width = min(padded_width, ceil(self.height * ratio))
            resized = cv2.resize(image, (width, self.height)).astype(np.float32)
            normalized = resized.transpose(2, 0, 1) / 255
            normalized -= 0.5
            normalized /= 0.5
            batch[i, :, :, :width] = normalized
        return batch
