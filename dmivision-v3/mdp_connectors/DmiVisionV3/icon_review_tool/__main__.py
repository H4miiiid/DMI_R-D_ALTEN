"""Launch the review tool with the same configuration as the V3 connector."""

import argparse
import json
from pathlib import Path

import uvicorn

from ..config import vision_options
from .app import create_app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("connector.json"))
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()
    try:
        path = args.config.expanduser().resolve()
        _, _, options = vision_options(json.loads(path.read_text(encoding="utf-8"))["vision"], path.parent)
    except (OSError, KeyError, TypeError, ValueError) as error:
        parser.error(str(error))
    uvicorn.run(create_app(options.icon_library_directory), host="127.0.0.1",
                port=args.port, proxy_headers=False)


if __name__ == "__main__":
    main()
