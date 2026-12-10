"""Run a recorded V3 capture independently of MDP Link."""

import argparse
import json
from pathlib import Path

from . import CalibrationSetup, RuntimeConfig, Source, VisionRuntime


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", type=Path, required=True)
    parser.add_argument("--monitor", required=True, help="Name or ID of the monitor being captured")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--detector", type=Path, required=True)
    parser.add_argument("--ocr-python", type=Path, help="Override the runtime's Python for the OCR worker")
    parser.add_argument("--ocr-models", type=Path, required=True)
    parser.add_argument("--sense-calibration", type=Path, default=Path("calibration/sense.json"))
    parser.add_argument("--legacy-sense-fixed-setup", action="store_true")
    parser.add_argument("--profile-database", type=Path, default=Path("monitor-profiles.sqlite3"))
    parser.add_argument("--calibration-setup", type=Path, help="JSON file describing the current setup")
    parser.add_argument("--alignment-change-threshold-mm", type=float, default=5.0)
    args = parser.parse_args(argv)
    try:
        setup = CalibrationSetup(**json.loads(args.calibration_setup.read_text(encoding="utf-8"))) if args.calibration_setup else None
        config = RuntimeConfig(args.detector, args.ocr_python, args.ocr_models, args.sense_calibration,
                               profile_database=args.profile_database, calibration_setup=setup,
                               alignment_change_threshold_mm=args.alignment_change_threshold_mm,
                               legacy_sense_fixed_setup=args.legacy_sense_fixed_setup)
    except (OSError, TypeError, ValueError) as error:
        parser.error(str(error))
    runtime = VisionRuntime(config)
    try:
        runtime.prepare()
        result = runtime.run(Source("file", str(args.file)), args.output_dir, monitor=args.monitor, preview=False)
        print(result.path)
        return 0
    finally:
        runtime.close()
