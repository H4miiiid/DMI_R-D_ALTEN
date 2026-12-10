"""Build the unsigned V3 handoff in an isolated output directory."""

import argparse
from hashlib import file_digest
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

from dmi_computer_vision.scripts.v3_i1_replay import LOCK, LOCK_SHA256
from dmi_computer_vision.scripts.v3_i2_replay import QUALIFICATION
from dmi_computer_vision.src.dmi.v3.adapters import V3_CHECKPOINT, V3_CHECKPOINT_SHA256
from dmi_computer_vision.src.dmi.v3.paddle_worker import CROP_MODEL, CROP_MODEL_SHA256
from dmi_computer_vision.src.dmi.v3.recognition import ASSET_DIRECTORY, icon_assets, icon_id

CONNECTOR = Path("dmivision-v3")
PROJECT = Path("dmi-vision-v3")
VISION = Path("dmi_computer_vision/src/dmi")
SHARED = Path("dmi_robot_master/integration/shared")

VENDOR_FILES = [
    VISION / "shared/detection/display_geometry.py",
    VISION / "shared/detection/icons.py",
    VISION / "shared/io/camera.py",
    VISION / "shared/utils/image_ops.py",
    VISION / "shared/mode_observation.py",
    *(VISION / "v3" / f"{name}.py" for name in (
        "adapters", "calibration", "calibration_store", "capture", "icon_review", "inventory", "locking", "monitor_profiles", "observations",
        "paddle_recognition", "paddle_worker", "preview",
        "projection", "recognition", "reduction", "runtime", "snapshot", "sources",
    )),
    SHARED / "acquisition/camera.py",
    SHARED / "calibration/calibration.py",
]
CALIBRATION_TOOL_FILES = [
    "mdp_connectors/DmiVisionV3/calibration_tool/" + name for name in (
        "__init__.py", "__main__.py", "app.py", "static/index.html", "static/tool.css", "static/tool.js",
    )
]
ICON_REVIEW_TOOL_FILES = [
    "mdp_connectors/DmiVisionV3/icon_review_tool/" + name for name in (
        "__init__.py", "__main__.py", "app.py", "static/index.html", "static/tool.css", "static/tool.js",
    )
]
CONNECTOR_FILES = [
    "README.md", "manifest.json", "mdp_connectors/__init__.py",
    *("mdp_connectors/DmiVisionV3/" + name for name in (
        "__init__.py", "blocks.json", "config.py", "connector.json.example", "connector.py",
        "profili/vision/vision_base.json", "saved.py",
    )),
]


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def verify(path, expected):
    if digest(path) != expected:
        raise ValueError(f"Hash mismatch: {path}")


def stage_runtime(directory, project=PROJECT):
    shutil.copyfile(project / "pyproject.toml", directory / "pyproject.toml")
    shutil.copyfile(project / "README.md", directory / "README.md")
    package = directory / "dmi_vision_v3"
    package.mkdir()
    for name in ("__init__.py", "cli.py"):
        shutil.copyfile(PROJECT / "dmi_vision_v3" / name, package / name)
    vendor = package / "_vendor"
    for source in VENDOR_FILES:
        destination = vendor / source
        destination.parent.mkdir(parents=True, exist_ok=True)
        for parent in destination.parents:
            if parent == package:
                break
            (parent / "__init__.py").touch()
        text = source.read_text(encoding="utf-8")
        for namespace in ("dmi_computer_vision", "dmi_robot_master"):
            text = text.replace(f"from {namespace}.", f"from dmi_vision_v3._vendor.{namespace}.")
        destination.write_text(text, encoding="utf-8")
    for path in icon_assets():
        relative = path.relative_to(ASSET_DIRECTORY)
        if relative.parts[0] == "sense":
            name = icon_id(path) + ".bmp"
            if name.startswith("level"):
                relative = Path("levels") / name
            elif name.startswith("MO_"):
                relative = Path("modes") / ("box_16" if path.parent.name == "yellow_labels" else "box_14") / name
            else:
                relative = Path("modes", name) if name == "power.bmp" else Path(name)
        target = vendor / ASSET_DIRECTORY.relative_to(Path.cwd()) / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)


def verified_models(qualification):
    model_root = Path(qualification["ocr"]["PP-OCRv6 Tiny"]["local_path"])
    models = {V3_CHECKPOINT: ("models/best_yolo26n.pt", V3_CHECKPOINT_SHA256)}
    models.update({model_root / CROP_MODEL / name: (f"models/paddle/{CROP_MODEL}/{name}", sha)
                   for name, sha in CROP_MODEL_SHA256.items()})
    for path, (_, sha) in models.items():
        verify(path, sha)
    return models


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"v3_i6_[A-Za-z0-9_-]+", args.run_id):
        parser.error("Use a unique V3-I6 run ID")
    release = Path("runs/V3") / args.run_id
    release.mkdir(exist_ok=False)
    qualification = json.loads(QUALIFICATION.read_text())
    paddle_env = qualification["environments"]["paddle_ocr_standalone"]
    paddle_lock = Path(paddle_env["requirements"])
    verify(LOCK, LOCK_SHA256)
    verify(paddle_lock, paddle_env["sha256"])
    models = verified_models(qualification)

    with TemporaryDirectory(prefix="dmi-v3-wheel-") as work:
        staging = Path(work)
        stage_runtime(staging)
        subprocess.run([sys.executable, "-m", "pip", "--disable-pip-version-check", "wheel",
                        "--no-deps", "--no-build-isolation", "--no-index",
                        "--wheel-dir", str(release.absolute()), str(staging)], check=True)
    wheel, = release.glob("*.whl")
    connector = release / "dmivision-v3-3.0.0-unsigned.zip"
    with ZipFile(connector, "w", ZIP_DEFLATED) as archive:
        for name in CONNECTOR_FILES:
            archive.write(CONNECTOR / name, name)
    models_zip = release / "dmi-vision-v3-models.zip"
    with ZipFile(models_zip, "w", ZIP_DEFLATED) as archive:
        for path, (name, _) in models.items():
            archive.write(path, name)
    files = [wheel, connector, models_zip]
    for source, name in [(LOCK, "requirements-detector.txt"), (paddle_lock, "requirements-paddle.txt"),
                         (PROJECT / "README.md", "runtime-setup.md"), (CONNECTOR / "README.md", "connector-setup.md")]:
        target = release / name
        shutil.copyfile(source, target)
        files.append(target)
    manifest = {"status": "built", "connector_signing": "unsigned", "runtime_python": "3.13",
                "files": {p.name: {"sha256": digest(p), "bytes": p.stat().st_size} for p in files},
                "model_sha256": {name: sha for name, sha in models.values()}}
    (release / "handoff.json").write_text(json.dumps(manifest, indent=2) + "\n")
    with ZipFile(release / "dmi-vision-v3-handoff.zip", "w", ZIP_DEFLATED) as archive:
        for path in [*files, release / "handoff.json"]:
            archive.write(path, path.name)
    print(release)


if __name__ == "__main__":
    main()
