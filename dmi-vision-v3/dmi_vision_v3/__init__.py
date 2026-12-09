"""Public DMI Vision V3 API, with isolated and lazily loaded internals."""

from importlib import import_module

_MODULES = {
    "CaptureBusy": "capture", "CaptureCancelled": "capture", "CaptureResult": "capture",
    "jpeg_at_width": "preview", "thumbnail": "preview", "icon_assets": "recognition",
    "RuntimeConfig": "runtime", "VisionRuntime": "runtime", "Source": "sources",
}
__all__ = list(_MODULES)


def __getattr__(name):
    module = _MODULES.get(name)
    if module is None:
        raise AttributeError(name)
    return getattr(import_module(f"._vendor.dmi_computer_vision.src.dmi.v3.{module}", __name__), name)
