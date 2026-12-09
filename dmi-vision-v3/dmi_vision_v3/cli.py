"""Run a recorded V3 capture independently of MDP Link."""

import argparse
from pathlib import Path

from . import RuntimeConfig, Source, VisionRuntime


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", type=Path, required=True)
    parser.add_argument("--monitor", choices=("SENSE", "TWINS"), required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--detector", type=Path, required=True)
    parser.add_argument("--ocr-python", type=Path, help="Override the runtime's Python for the OCR worker")
    parser.add_argument("--ocr-models", type=Path, required=True)
    parser.add_argument("--sense-calibration", type=Path, default=Path("calibration/sense.json"))
    args = parser.parse_args(argv)
    runtime = VisionRuntime(RuntimeConfig(args.detector, args.ocr_python, args.ocr_models, args.sense_calibration))
    try:
        runtime.prepare()
        result = runtime.run(Source("file", str(args.file)), args.output_dir, monitor=args.monitor, preview=False)
        print(result.path)
        return 0
    finally:
        runtime.close()
