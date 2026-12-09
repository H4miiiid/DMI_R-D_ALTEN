"""Direct observation-only projection through the configured SENSE homography."""

from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from dmi_robot_master.integration.shared.calibration.calibration import read_json, transform_point

DEFAULT_SENSE_CALIBRATION = (
    Path(__file__).resolve().parents[4] / "dmi_robot_config/local/step10_sense_offline/driver03.candidate.json"
)


@dataclass(frozen=True)
class SenseProjector:
    calibration_id: str | None
    _matrix: np.ndarray | None = field(repr=False, compare=False)
    reason: str | None = None
    error: str | None = None

    @classmethod
    def load(cls, path: str | Path = DEFAULT_SENSE_CALIBRATION) -> "SenseProjector":
        try:
            document = read_json(Path(path).expanduser().resolve())
        except FileNotFoundError as error:
            return cls(None, None, "missing_artifact", str(error))
        except (OSError, ValueError, RuntimeError) as error:
            return cls(None, None, "unreadable_artifact", str(error))
        try:
            calibration_id = document["calibration_id"]
            if not isinstance(calibration_id, str) or not calibration_id.strip():
                raise ValueError("The artifact requires a calibration ID")
            matrix = np.asarray(document["models"]["homography"]["matrix"])
            if matrix.shape != (3, 3) or matrix.dtype.kind not in "iuf":
                raise ValueError("Expected a numeric 3×3 homography")
            matrix = matrix.astype(np.float64)
            if not np.isfinite(matrix).all() or np.linalg.matrix_rank(matrix) != 3:
                raise ValueError("Expected a finite, nonsingular homography")
        except (KeyError, TypeError, ValueError, OverflowError) as error:
            return cls(None, None, "invalid_homography", str(error))
        matrix.setflags(write=False)
        return cls(calibration_id, matrix)

    def apply(self, elements: list[dict]) -> dict:
        """Project the exported pixel centres and report millimetres to one decimal place."""
        errors = {}
        for element in elements:
            if element["class"] not in {"button", "input field"}:
                continue
            element["centre_mm"] = None
            if self._matrix is None:
                continue
            pixel = element.get("centre_px")
            if pixel is None:
                errors[element["element_id"]] = "Missing centre_px"
                continue
            try:
                # The shared helper handles invalid points and unstable homogeneous division.
                with np.errstate(over="raise", invalid="raise", divide="raise"):
                    xy = transform_point(self._matrix, pixel)
                element["centre_mm"] = [round(coordinate, 1) for coordinate in xy]
            except (ValueError, FloatingPointError) as error:
                errors[element["element_id"]] = str(error)

        if self._matrix is None:
            return {"status": "unavailable", "id": None, "reason": self.reason, "error": self.error}
        metadata = {"status": "available", "id": self.calibration_id, "model": "homography"}
        if errors:
            metadata.update(status="projection_error", projection_errors=errors)
        return metadata
