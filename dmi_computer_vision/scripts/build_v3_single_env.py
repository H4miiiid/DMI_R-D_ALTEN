"""Build a native, unsigned V3 candidate with a hashed, offline pip wheelhouse."""

import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tomllib
from zipfile import ZIP_DEFLATED, ZipFile

from dmi_computer_vision.scripts.build_v3_handoff import (
    CALIBRATION_TOOL_FILES, ICON_REVIEW_TOOL_FILES, CONNECTOR, CONNECTOR_FILES, PROJECT, QUALIFICATION, digest, stage_runtime,
    verified_models, verify,
)
from dmi_computer_vision.scripts.repack_v3_ultralytics import VERSION, WHEEL, WHEEL_SHA256

CANDIDATE = PROJECT / "single-env"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id")
    parser.add_argument("--wheelhouse", type=Path, help="Reuse an existing native dependency wheelhouse offline")
    args = parser.parse_args()
    if not re.fullmatch(r"v3_single_venv_[A-Za-z0-9_-]+", args.run_id):
        parser.error("Use a unique v3_single_venv_ run ID")
    release = (Path("runs/V3") / args.run_id).absolute()
    release.mkdir(exist_ok=False)
    recipe = subprocess.check_output(
        ["uv", "export", "--project", str(CANDIDATE), "--locked", "--no-emit-project",
         "--extra", "calibration-tool",
         "--no-emit-package", "ultralytics", "--emit-index-url", "--no-header"],
        text=True,
    )
    derived = CANDIDATE / ".wheels" / WHEEL
    verify(derived, WHEEL_SHA256)
    wheelhouse = release / "wheelhouse"
    wheelhouse.mkdir()
    shutil.copyfile(derived, wheelhouse / derived.name)
    upstream = release / "download-requirements.txt"
    patched_requirement = f"ultralytics=={VERSION} --hash=sha256:{WHEEL_SHA256}\n"
    upstream.write_text(recipe + patched_requirement, encoding="utf-8")
    source = ["--no-index", "--find-links", str(args.wheelhouse.resolve())] if args.wheelhouse else []
    subprocess.run([sys.executable, "-m", "pip", "--isolated", "download", *source, "--no-cache-dir", "--require-hashes",
                    "--only-binary=:all:", "--find-links", str(wheelhouse),
                    "--dest", str(wheelhouse), "-r", str(upstream)], check=True)
    staging = release / "source"
    staging.mkdir()
    stage_runtime(staging, CANDIDATE)
    subprocess.run(["uv", "build", "--no-sources", "--wheel", "--no-create-gitignore",
                    "--out-dir", str(wheelhouse), str(staging)], check=True)
    wheel, = wheelhouse.glob("dmi_vision_v3-*.whl")
    version = tomllib.loads((CANDIDATE / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    locked = "".join(line for line in recipe.splitlines(keepends=True)
                     if not line.startswith(("--index-url", "--extra-index-url")))
    (release / "requirements.txt").write_text(
        locked + patched_requirement + f"dmi-vision-v3=={version} --hash=sha256:{digest(wheel)}\n",
        encoding="utf-8",
    )
    connector = release / f"dmivision-v3-{version}-unsigned.zip"
    manifest = json.loads((CONNECTOR / "manifest.json").read_text(encoding="utf-8"))
    prior_version = f'VERSION = "{manifest["version"]}"'
    manifest["version"] = version
    with ZipFile(connector, "x", ZIP_DEFLATED) as archive:
        for name in (*CONNECTOR_FILES, *CALIBRATION_TOOL_FILES, *ICON_REVIEW_TOOL_FILES):
            if name == "manifest.json":
                archive.writestr(name, json.dumps(manifest, indent=2) + "\n")
            elif name.endswith("/connector.py"):
                source = (CONNECTOR / name).read_text(encoding="utf-8")
                if source.count(prior_version) != 1:
                    raise ValueError("Connector's advertised version differs from its manifest")
                archive.writestr(name, source.replace(prior_version, f'VERSION = "{version}"', 1))
            elif name.endswith("/connector.json.example"):
                config = json.loads((CONNECTOR / name).read_text(encoding="utf-8"))
                del config["vision"]["ocr_python"]
                archive.writestr(name, json.dumps(config, indent=2) + "\n")
            elif name == "README.md":
                setup = (CANDIDATE / "README.md").read_text(encoding="utf-8")
                blocks = (CONNECTOR / name).read_text(encoding="utf-8").split("## Main blocks", 1)[1]
                archive.writestr(name, setup + "\n## Main blocks" + blocks)
            else:
                archive.write(CONNECTOR / name, name)
    models = verified_models(json.loads(QUALIFICATION.read_text(encoding="utf-8")))
    with ZipFile(release / "dmi-vision-v3-models.zip", "x", ZIP_DEFLATED) as archive:
        for path, (name, _) in models.items():
            archive.write(path, name)
    print(release)


if __name__ == "__main__":
    main()
