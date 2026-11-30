"""Inspect candidate recordings and report their hashes, timing and decoded span."""

import argparse
import json
from pathlib import Path

from dmi_computer_vision.src.dmi.v3.inventory import discover, inspect_video


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("dmi_computer_vision/data/videos/dev"))
    args = parser.parse_args()
    for group, path in discover(args.root):
        metadata, _ = inspect_video(path)
        print(json.dumps({"group": group, "path": str(path), **metadata}))


if __name__ == "__main__":
    main()
