"""Combine a native V3 build with the documentation and qualification evidence."""

import argparse
from hashlib import file_digest, sha256
from pathlib import Path
import tomllib
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile


def package(native, output, evidence):
    project = Path("dmi-vision-v3/single-env")
    docs = Path("dmivision-v3/docs")
    version = tomllib.loads((native / "source/pyproject.toml").read_text())["project"]["version"]
    if (native / "source/pyproject.toml").read_bytes() != (project / "pyproject.toml").read_bytes():
        raise ValueError("The native wheel and the project definition must come from the same build")
    names = {}
    files = {
        "README.md": docs / "INTEGRATION.md",
        "OPERATOR.md": docs / "OPERATOR.md",
        "config/connector.example.json": docs / "connector.example.json",
        "config/monitor-profile.example.json": docs / "monitor-profile.example.json",
        "requirements.txt": native / "requirements.txt",
        "lock/pyproject.toml": project / "pyproject.toml",
        "lock/uv.lock": project / "uv.lock",
        "source/pyproject.toml": native / "source/pyproject.toml",
        "source/README.md": native / "source/README.md",
    }
    for path in (native / "source/dmi_vision_v3").rglob("*"):
        if path.is_file() and path.suffix != ".pyc" and "__pycache__" not in path.parts:
            files[path.relative_to(native).as_posix()] = path
    for path in (native / "wheelhouse").glob("*.whl"):
        files[f"wheelhouse/{path.name}"] = path
    for path in evidence:
        files[f"validation/{path.name}"] = path
    with ZipFile(output, "x", ZIP_DEFLATED) as archive:
        for name, path in sorted(files.items()):
            with path.open("rb") as stream:
                names[name] = file_digest(stream, "sha256").hexdigest()
            archive.write(path, name, compress_type=ZIP_STORED if path.suffix == ".whl" else ZIP_DEFLATED)
        for component in (f"dmivision-v3-{version}-unsigned.zip", "dmi-vision-v3-models.zip"):
            with ZipFile(native / component) as source:
                for name in sorted(source.namelist()):
                    data = source.read(name)
                    destination = f"connector/{name}"
                    names[destination] = sha256(data).hexdigest()
                    archive.writestr(destination, data)
        archive.writestr("SHA256SUMS", "".join(f"{digest}  {name}\n" for name, digest in sorted(names.items())))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("native_build", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("evidence", nargs="*", type=Path)
    args = parser.parse_args()
    package(args.native_build, args.output, args.evidence)
