"""Entry point for a separately authorized V3 recorded-video run.

Run as a module from the repository root in the isolated V3 environment.
"""

import argparse
from contextlib import ExitStack
from hashlib import sha256 as digest_bytes
import json
import os
from pathlib import Path
import platform
import re
import resource
import subprocess
import sys
from time import perf_counter


DETECTORS = ("OmniParser V2", "YOLO26n", "YOLO11n", "NanoDet-Plus-m-416")
OCR_ENGINES = ("Tesseract", "PP-OCRv6 Tiny", "PP-OCRv5 Mobile")
MATRIX = {f"C{index:02}": pair for index, pair in enumerate(
    ((detector, ocr) for detector in DETECTORS for ocr in OCR_ENGINES), 1
)}
RUNS = Path("runs/V3")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("combination", choices=MATRIX)
    parser.add_argument("run_id", help="Unique output directory name")
    parser.add_argument("--preflight", type=Path, default=RUNS / "preflight")
    parser.add_argument("--selection", type=Path, help="Frozen subset of the preflight inventory")
    parser.add_argument("--feasibility", action="store_true", help="Allow only the explicitly supported generic feasibility setup")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", args.run_id):
        parser.error("Use an alphanumeric run ID with optional underscores or hyphens")
    detector_name, ocr_name = MATRIX[args.combination]
    qualification = json.loads((args.preflight / "qualification.json").read_text())
    detector_spec = qualification["detectors"][detector_name]
    ocr_spec = qualification["ocr"][ocr_name]
    if detector_spec["status"] != "qualified" and not (
        args.feasibility and args.combination in {"C01", "C02", "C03"} and detector_spec["cpu_smoke_passed"]
    ):
        parser.error(f"{detector_name}: {detector_spec['limitation']}")
    if ocr_spec["status"] not in {"qualified", "standalone_cpu_passed"}:
        parser.error(f"{ocr_name}: {ocr_spec['limitation']}")
    if detector_name == "NanoDet-Plus-m-416":
        parser.error("The stock NanoDet checkpoint lacks a DMI adapter and qualified classes")
    cache = Path("outputs/v3_preflight")
    os.environ.update({"YOLO_CONFIG_DIR": str((cache / "ultralytics").resolve()),
                       "MPLCONFIGDIR": str((cache / "matplotlib").resolve()),
                       "PADDLE_PDX_CACHE_HOME": str((cache / "paddle_cache").resolve()),
                       "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1"})
    import cv2
    import numpy as np

    from dmi_computer_vision.src.dmi.shared.output.json_writer import write_record
    from dmi_computer_vision.src.dmi.v3.adapters import (
        OMNIPARSER_SHA256, TesseractOCR, UltralyticsDetector,
    )
    from dmi_computer_vision.src.dmi.v3.inventory import sha256
    from dmi_computer_vision.src.dmi.v3.paddle_worker import PaddleWorker
    from dmi_computer_vision.src.dmi.v3.profiles import ProfileChecklist
    from dmi_computer_vision.src.dmi.v3.runner import run_recording

    cv2.setNumThreads(1)
    manifest_path = args.preflight / "source_manifest.json"
    manifest = json.loads(manifest_path.read_text())
    if manifest["schema_version"] != 1 or sha256(manifest_path) != qualification["manifest_sha256"]:
        parser.error("Source manifest differs from the frozen preflight inventory")
    parent_manifest_path = manifest_path
    if args.selection is not None:
        manifest_path = args.selection
        selection = json.loads(manifest_path.read_text())
        frozen_sources = {row["path"]: row for row in manifest["sources"]}
        selected_sources = selection["sources"]
        paths = {row["path"] for row in selected_sources}
        if (selection["parent_manifest_sha256"] != qualification["manifest_sha256"]
                or len(paths) != len(selected_sources) or not selected_sources
                or any(frozen_sources.get(row["path"]) != row for row in selected_sources)):
            parser.error("Source selection must use unchanged, distinct entries from preflight")
        manifest = selection
    elif args.combination != "C01":
        parser.error("Use the operator-selected recordings for C02 and later")
    lock_path = args.preflight / "requirements.lock.txt"
    installed = subprocess.check_output([sys.executable, "-m", "pip", "freeze", "--all"])
    if digest_bytes(installed).hexdigest() != sha256(lock_path):
        parser.error("Python dependencies differ from the frozen preflight environment")
    if detector_name == "OmniParser V2" and detector_spec["sha256"] != OMNIPARSER_SHA256:
        parser.error("C01–C03 require the original pinned OmniParser V2 detector")
    destination = RUNS / args.combination / args.run_id
    settings = qualification["settings"]
    metadata = {
        "combination": args.combination, "detector": detector_name, "ocr": ocr_name,
        "detector_artifact": detector_spec, "ocr_artifact": ocr_spec, "settings": settings,
        "feasibility_only": detector_spec["status"] != "qualified",
        "manifest_sha256": sha256(manifest_path), "dependency_lock_sha256": sha256(lock_path),
        "platform": platform.platform(),
    }
    if ocr_name != "Tesseract":
        paddle_env = qualification["environments"]["paddle_ocr_standalone"]
        python = Path(paddle_env["python"])
        paddle_lock = Path(paddle_env["requirements"])
        paddle_installed = subprocess.check_output([str(python), "-m", "pip", "freeze", "--all"])
        if digest_bytes(paddle_installed).hexdigest() != paddle_env["sha256"] or sha256(paddle_lock) != paddle_env["sha256"]:
            parser.error("Paddle dependencies differ from the frozen preflight environment")
        metadata["paddle_dependency_lock_sha256"] = paddle_env["sha256"]
        metadata["ocr_transport"] = "one synchronous, lossless BGR frame at a time through local process pipes"
    metadata["parent_manifest_sha256"] = sha256(parent_manifest_path)
    code = sorted(Path("dmi_computer_vision/src/dmi/v3").glob("*.py"))
    metadata["code_sha256"] = {str(path): sha256(path) for path in [Path(__file__), *code]}
    profile_path = Path("dmi_robot_master/integration/v2/screen_profiles.json")
    metadata["profiles_sha256"] = sha256(profile_path)
    checklist = ProfileChecklist(profile_path)
    summary = {**metadata, "schema_version": 1, "sources": [], "status": "running",
               "source_manifest": str(manifest_path),
               "ocr_timing": "combined text detection and recognition",
               "p95_bucket_width_seconds": 0.001,
               "limitations": ["Scoring requires independent per-element references.",
                               "Unqualified roles remain unknown."]}
    destination.mkdir(parents=True, exist_ok=False)
    started = perf_counter()
    try:
        with ExitStack() as stack:
            detector = UltralyticsDetector(Path(detector_spec["local_path"]), detector_spec["sha256"],
                                          kinds=detector_spec.get("class_map"), **settings["detector"])
            stack.callback(detector.close)
            if ocr_name == "Tesseract":
                ocr = TesseractOCR(Path(ocr_spec["executable"]), Path(ocr_spec["tessdata"]),
                                   ocr_spec["sha256"])
            else:
                root = Path(ocr_spec["local_path"])
                for relative, digest in ocr_spec["file_sha256"].items():
                    if sha256(root / relative) != digest:
                        raise ValueError(f"Hash mismatch for {relative}")
                ocr = PaddleWorker(python, ocr_name, root)
            stack.callback(ocr.close)
            warmed = perf_counter()
            for _ in range(settings["warmup_frames"]):
                blank = np.zeros((480, 640, 3), dtype=np.uint8)
                detector.detect(blank)
                ocr.read(blank)
            summary["initialization_seconds"] = warmed - started
            summary["warmup_seconds"] = perf_counter() - warmed
            for source in manifest["sources"]:
                summary["sources"].append(run_recording(source, destination, detector, ocr, metadata, checklist))
        summary["status"] = "complete"
    except BaseException as exc:
        summary.update(status="failed", failure=f"{type(exc).__name__}: {exc}")
        raise
    finally:
        summary["runtime_seconds"] = perf_counter() - started
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        summary["peak_process_rss_bytes"] = rss if sys.platform == "darwin" else rss * 1024
        if ocr_name != "Tesseract":
            child = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
            summary["peak_child_rss_bytes"] = child if sys.platform == "darwin" else child * 1024
        with (destination / "summary.json").open("x") as stream:
            write_record(stream, summary)


if __name__ == "__main__":
    main()
