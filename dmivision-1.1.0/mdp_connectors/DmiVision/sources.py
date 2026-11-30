"""Configurazione della sorgente e della cattura V2."""
from pathlib import Path

from mdp_link import ConfigError

from dmi_vision_v2.capture import Mapping, Source

DEFAULT_WIDTH, DEFAULT_HEIGHT = 1280, 720


def _path(value, directory):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("serve un percorso non vuoto")
    return str((directory / Path(value).expanduser()).resolve())


def parse_section(section, directory=None):
    """I percorsi relativi partono dalla directory di connector.json."""
    section = {} if section is None else section
    if not isinstance(section, dict):
        raise ConfigError("section 'vision' must be a JSON object")
    directory = Path.cwd() if directory is None else Path(directory)
    kind = section.get("source", "camera")
    width, height = section.get("width"), section.get("height")
    try:
        if kind == "file":
            address = _path(section.get("file"), directory)
        elif kind == "bridge":
            address = section.get("url")
        else:
            address = section.get("camera", 0)
            if width is None and height is None:
                width, height = DEFAULT_WIDTH, DEFAULT_HEIGHT
        source = Source(kind, address, width, height)
        output = _path(section.get("output_dir", "captures"), directory)
        options = section.get("mapping")
        mapping = None
        if options is not None:
            if not isinstance(options, dict):
                raise ValueError("mapping must be a JSON object")
            mapping = Mapping(_path(options.get("calibration"), directory),
                              _path(options.get("reference"), directory), options.get("origin_epoch"))
    except (TypeError, ValueError) as exc:
        raise ConfigError("section 'vision': %s" % exc) from exc
    return source, output, mapping
