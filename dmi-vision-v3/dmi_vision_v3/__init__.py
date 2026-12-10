"""Public DMI Vision V3 API, with isolated and lazily loaded internals."""

from importlib import import_module

_MODULES = {
    "CaptureBusy": "capture", "CaptureCancelled": "capture", "CaptureResult": "capture",
    "jpeg_at_width": "preview", "thumbnail": "preview", "icon_assets": "recognition",
    "icon_id": "recognition", "IconReview": "icon_review",
    "RuntimeConfig": "runtime", "VisionRuntime": "runtime", "Source": "sources",
    "MonitorProfiles": "monitor_profiles", "monitor_name": "monitor_profiles",
    "DisplayScope": "observations",
    "CalibrationResult": "calibration", "Correspondence": "calibration", "PhysicalFrame": "calibration",
    "MAX_CHECK_ERROR_MM": "calibration",
    "fit_calibration": "calibration", "stable_reference": "calibration",
    "CalibrationSetup": "calibration_store", "CalibrationStore": "calibration_store",
    "SenseProjector": "projection",
}
__all__ = list(_MODULES)


def __getattr__(name):
    module = _MODULES.get(name)
    if module is None:
        raise AttributeError(name)
    return getattr(import_module(f"._vendor.dmi_computer_vision.src.dmi.v3.{module}", __name__), name)
