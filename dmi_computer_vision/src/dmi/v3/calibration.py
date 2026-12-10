"""Fit and independently check a native-pixel to millimetre homography."""

from dataclasses import dataclass
from math import dist, isfinite, sqrt
from statistics import median
from typing import Sequence

import cv2
import numpy as np

from dmi_robot_master.integration.shared.calibration.calibration import transform_point

from .observations import DisplayScope, Point

MAX_CHECK_ERROR_MM = 3.0
MIN_FIT_COVERAGE = 0.60
RANSAC_ERROR_MM = 2.0
MAX_NORMALIZED_CONDITION = 10_000
MAX_REFERENCE_JITTER_PX = 3.0


@dataclass(frozen=True)
class Correspondence:
    pixel: Point
    physical_mm: Point


@dataclass(frozen=True)
class PhysicalFrame:
    id: str
    origin: str
    x_direction: str
    y_direction: str

    def __post_init__(self):
        if not all(isinstance(value, str) and value.strip()
                   for value in (self.id, self.origin, self.x_direction, self.y_direction)):
            raise ValueError("The physical frame requires an ID, origin, and both axis directions")


@dataclass(frozen=True)
class StableReference:
    pixel: Point
    jitter_px: float
    frame_ids: tuple[int, ...]


def _point(value: Point) -> Point:
    if len(value) != 2 or not all(isinstance(item, (int, float, np.integer, np.floating))
                                  and not isinstance(item, bool) and np.isfinite(item) for item in value):
        raise ValueError("Reference coordinates must be finite x/y pairs")
    return float(value[0]), float(value[1])


def stable_reference(observations: Sequence[tuple[int, Point]]) -> StableReference:
    """Reduce measurements of the same reference across distinct captured frames."""
    frame_ids = tuple(frame for frame, _ in observations)
    if (len(frame_ids) < 3 or any(type(frame) is not int or frame < 0 for frame in frame_ids)
            or len(set(frame_ids)) != len(frame_ids)):
        raise ValueError("A detected reference requires at least three distinct frames")
    points = [_point(pixel) for _, pixel in observations]
    center = tuple(median(axis) for axis in zip(*points, strict=True))
    jitter = max(dist(center, pixel) for pixel in points)
    if jitter > MAX_REFERENCE_JITTER_PX:
        raise ValueError(f"Unstable reference ({jitter:.2f} px from its median). Select a point on the frozen image.")
    return StableReference(center, jitter, frame_ids)


@dataclass(frozen=True)
class ErrorMetrics:
    mean_mm: float
    median_mm: float
    rmse_mm: float
    max_mm: float


@dataclass(frozen=True)
class CalibrationResult:
    display_id: str
    physical_frame: PhysicalFrame
    matrix: tuple[tuple[float, float, float], ...]
    operating_area: tuple[Point, ...]
    fit_coverage: float
    excluded_fit_indices: tuple[int, ...]
    fit_errors_mm: tuple[float, ...]
    check_errors_mm: tuple[float, ...]
    metrics: ErrorMetrics
    rejection_reason: str | None

    @property
    def accepted(self) -> bool:
        return self.rejection_reason is None

    def project(self, pixel: Point) -> Point | None:
        """Return a physical observation inside the supported area."""
        if not self.accepted:
            return None
        point = _point(pixel)
        if not _contains(np.asarray(self.operating_area, dtype=np.float32), point):
            return None
        x, y = transform_point(self.matrix, point)
        return x, y


def _contains(contour, point):
    return cv2.pointPolygonTest(contour, tuple(point), True) >= -1e-4


def _normalizer(points):
    center = points.mean(axis=0)
    distance = np.linalg.norm(points - center, axis=1).mean()
    if distance <= 0 or np.linalg.matrix_rank(points - center) != 2:
        raise ValueError("Degenerate or collinear reference points")
    scale = sqrt(2) / distance
    return np.array([[scale, 0, -scale * center[0]], [0, scale, -scale * center[1]], [0, 0, 1]])


def _fit(pixels, physical):
    image_basis = _normalizer(pixels)
    physical_basis = _normalizer(physical)
    normalized_px = (pixels @ image_basis[:2, :2].T) + image_basis[:2, 2]
    normalized_mm = (physical @ physical_basis[:2, :2].T) + physical_basis[:2, 2]
    matrix, _ = cv2.findHomography(normalized_px, normalized_mm, method=0)
    if (matrix is None or not np.isfinite(matrix).all()
            or np.linalg.cond(matrix) > MAX_NORMALIZED_CONDITION):
        raise ValueError("Ill-conditioned homography")
    return np.linalg.inv(physical_basis) @ matrix @ image_basis


def fit_calibration(display: DisplayScope, physical_frame: PhysicalFrame,
                    fit_points: Sequence[Correspondence], check_points: Sequence[Correspondence],
                    *, reviewed_outliers: Sequence[int] = (),
                    evaluation_max_mm: float = MAX_CHECK_ERROR_MM) -> CalibrationResult:
    """Use separate fit and check sets. Outliers require explicit review."""
    if type(evaluation_max_mm) not in (int, float) or not isfinite(evaluation_max_mm) or evaluation_max_mm <= 0:
        raise ValueError("The maximum evaluation error must be finite and positive")
    if len(fit_points) < 4 or len(check_points) < 3:
        raise ValueError("Provide at least four fit points and three independent check points")
    all_points = (*fit_points, *check_points)
    pixels = [_point(pair.pixel) for pair in all_points]
    physical = [_point(pair.physical_mm) for pair in all_points]
    if len(set(pixels)) != len(pixels) or len(set(physical)) != len(physical):
        raise ValueError("Fit and check points must be distinct in both coordinate systems")
    region = np.asarray(display.polygon, dtype=np.float32)
    region_area = cv2.contourArea(region)
    if region_area <= 0:
        raise ValueError("The selected display region must have positive area")
    if any(not _contains(region, point) for point in pixels):
        raise ValueError("Reference points must lie within the selected display region")

    offset = len(fit_points)
    fit_px, fit_mm = np.asarray(pixels[:offset]), np.asarray(physical[:offset])
    inliers = np.ones(offset, dtype=bool)
    if offset >= 6:
        _, mask = cv2.findHomography(fit_px, fit_mm, cv2.RANSAC, RANSAC_ERROR_MM)
        if mask is None or mask.sum() < max(4, (2 * offset + 2) // 3):
            raise ValueError("Too few consistent fit points")
        inliers = mask.ravel().astype(bool)
    area = cv2.convexHull(fit_px[inliers].astype(np.float32)).reshape(-1, 2)
    coverage = cv2.contourArea(area) / region_area
    if coverage < MIN_FIT_COVERAGE:
        raise ValueError("Fit points must cover at least 60% of the selected display area")
    checks = pixels[offset:]
    if any(not _contains(area, point) for point in checks):
        raise ValueError("Independent check points must lie inside the fit point hull")
    span = np.ptp(area, axis=0)
    distances = [cv2.pointPolygonTest(area, point, True) for point in checks]
    if (np.any(np.ptp(checks, axis=0) < 0.4 * span) or max(distances) < 0.1 * min(span)
            or sum(distance <= 0.25 * min(span) for distance in distances) < 2):
        raise ValueError("Spread independent checks across both axes, with interior and perimeter checks")

    matrix = _fit(fit_px[inliers], fit_mm[inliers])
    denominators = region @ matrix[2, :2] + matrix[2, 2]
    if not (np.all(denominators > 0) or np.all(denominators < 0)):
        raise ValueError("Homography horizon intersects the selected display region")
    for vertex in region:
        transform_point(matrix, vertex)

    errors = tuple(dist(transform_point(matrix, pixel), mm) for pixel, mm in zip(pixels, physical, strict=True))
    check_errors = errors[offset:]
    metrics = ErrorMetrics(float(np.mean(check_errors)), median(check_errors),
                           sqrt(float(np.mean(np.square(check_errors)))), max(check_errors))
    excluded = tuple(int(index) for index in np.flatnonzero(~inliers))
    rejection = None
    if metrics.max_mm > evaluation_max_mm:
        rejection = ("independent_error_exceeds_3_mm" if evaluation_max_mm == MAX_CHECK_ERROR_MM
                     else "independent_error_exceeds_evaluation_limit")
    elif set(excluded) != set(reviewed_outliers):
        rejection = "fit_outliers_need_review"
    return CalibrationResult(display.display_id, physical_frame, tuple(map(tuple, matrix.tolist())),
                             tuple(map(tuple, area.tolist())), coverage, excluded,
                             errors[:offset], check_errors, metrics, rejection)
