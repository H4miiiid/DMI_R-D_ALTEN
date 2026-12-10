"""Portable configuration for the V3 connector."""

from pathlib import Path
import math

from dmi_vision_v3 import CalibrationSetup, RuntimeConfig, Source


def parse_vision(section, base):
    from mdp_link import ConfigError

    if not isinstance(section, dict):
        raise ConfigError("La sezione vision deve essere un oggetto JSON.")
    try:
        return vision_options(section, base)
    except (TypeError, ValueError, OSError) as exc:
        raise ConfigError(f"Sezione vision: {exc}") from exc


def vision_options(section, base):
    """Resolve the same source, model and database paths for the tool and connector."""
    if not isinstance(section, dict):
        raise ValueError("The vision configuration must be a JSON object")

    def path(value, *, preserve_symlink=False):
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Percorso mancante o non valido.")
        candidate = base / Path(value).expanduser()
        return candidate.absolute() if preserve_symlink else candidate.resolve()

    kind = section.get("source")
    address = {
        "file": lambda: str(path(section.get("file"))),
        "camera": lambda: section.get("camera"),
        "bridge": lambda: section.get("url"),
    }.get(kind)
    if address is None:
        raise ValueError("Vision.source deve essere file, camera o bridge.")
    source = Source(kind, address(), section.get("width"), section.get("height"))
    seed = section.get("seed", 13)
    if type(seed) is not int:
        raise ValueError("Vision.seed deve essere un intero.")
    exclusions = tuple(tuple(box) for box in section.get("title_exclusions", ()))
    if any(len(box) != 4 or any(type(v) not in (int, float) or not math.isfinite(v) for v in box)
           or not (0 <= box[0] < box[2] and 0 <= box[1] < box[3]) for box in exclusions):
        raise ValueError("Vision.title_exclusions richiede rettangoli [x1, y1, x2, y2].")
    # Preserve the venv symlink when an older configuration names an interpreter.
    ocr_python = path(section["ocr_python"], preserve_symlink=True) if "ocr_python" in section else None
    setup = section.get("calibration_setup")
    config = RuntimeConfig(
        detector=path(section.get("detector", "models/best_yolo26n.pt")),
        ocr_python=ocr_python,
        ocr_models=path(section.get("ocr_models", "models/paddle")),
        sense_calibration=path(section.get("sense_calibration", "calibration/sense.json")),
        seed=seed, title_exclusions=exclusions,
        profile_database=path(section.get("profile_database", "monitor-profiles.sqlite3")),
        calibration_setup=CalibrationSetup(**setup) if setup is not None else None,
        alignment_change_threshold_mm=section.get("alignment_change_threshold_mm", 5.0),
        legacy_sense_fixed_setup=section.get("legacy_sense_fixed_setup", False),
        icon_library_directory=path(section.get("icon_library_directory", "icon-library")),
    )
    return source, path(section.get("output_dir", "captures")), config
