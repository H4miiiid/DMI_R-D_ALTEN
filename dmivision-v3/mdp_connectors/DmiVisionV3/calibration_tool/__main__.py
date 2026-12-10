"""Launch the Calibration Manager using the connector's configuration and interpreter."""

import argparse
import json
from pathlib import Path

import uvicorn

from ..config import vision_options
from .app import create_app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("connector.json"))
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    try:
        path = args.config.expanduser().resolve()
        source, _, options = vision_options(json.loads(path.read_text(encoding="utf-8"))["vision"], path.parent)
        app = create_app(options, source.calibration_source_id())
    except (OSError, KeyError, TypeError, ValueError) as error:
        parser.error(str(error))
    uvicorn.run(app, host="127.0.0.1", port=args.port, proxy_headers=False)


if __name__ == "__main__":
    main()
