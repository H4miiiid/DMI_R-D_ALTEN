"""Rebuild one audited upstream wheel with the candidate's OpenCV requirement."""

import argparse
from base64 import urlsafe_b64encode
import csv
from hashlib import file_digest, sha256
from io import StringIO
from pathlib import Path
from zipfile import ZipFile, ZipInfo

UPSTREAM_SHA256 = "261888048192da1f86ac59a2a2768eb64f30ca16f6c04c825079dfd35495890a"
WHEEL_SHA256 = "dd89bcae80ecfe075fe7a2e87e04d5379c04c533a773a86e78bdd602d32d47d3"
UPSTREAM_VERSION = "8.4.191"
VERSION = f"{UPSTREAM_VERSION}+dmi.1"
WHEEL = f"ultralytics-{VERSION}-py3-none-any.whl"
OLD_REQUIREMENT = b"Requires-Dist: opencv-python!=4.13.0.90,>=4.7.0\n"
REQUIREMENT = b"Requires-Dist: opencv-contrib-python==4.10.0.84\n"
DESTINATION = Path("dmi-vision-v3/single-env/.wheels")


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def repack(source, directory):
    if digest(source) != UPSTREAM_SHA256:
        raise ValueError(f"Unexpected upstream wheel SHA-256: {source}")
    old_info = f"ultralytics-{UPSTREAM_VERSION}.dist-info/"
    new_info = f"ultralytics-{VERSION}.dist-info/"
    record_name = new_info + "RECORD"

    with ZipFile(source) as upstream:
        files = {item.filename.replace(old_info, new_info, 1)
                 if item.filename.startswith(old_info) else item.filename: upstream.read(item)
                 for item in upstream.infolist() if not item.is_dir()}
    del files[record_name]
    metadata_name = new_info + "METADATA"
    metadata = files[metadata_name]
    old_version = f"Version: {UPSTREAM_VERSION}\n".encode()
    if metadata.count(OLD_REQUIREMENT) != 1 or metadata.count(old_version) != 1:
        raise ValueError("Upstream wheel metadata differs from the audited input")
    files[metadata_name] = metadata.replace(OLD_REQUIREMENT, REQUIREMENT, 1).replace(
        old_version, f"Version: {VERSION}\n".encode(), 1
    )

    record = StringIO()
    rows = csv.writer(record, lineterminator="\n")
    for name, content in sorted(files.items()):
        checksum = urlsafe_b64encode(sha256(content).digest()).decode().rstrip("=")
        rows.writerow((name, f"sha256={checksum}", len(content)))
    rows.writerow((record_name, "", ""))
    files[record_name] = record.getvalue().encode()

    directory.mkdir(parents=True, exist_ok=True)
    target = directory / WHEEL
    with ZipFile(target, "x") as archive:
        for name, content in sorted(files.items()):
            entry = ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, content)
    if digest(target) != WHEEL_SHA256:
        raise ValueError(f"Repacked wheel did not match the candidate SHA-256: {target}")
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("upstream", type=Path)
    args = parser.parse_args()
    wheel = repack(args.upstream, DESTINATION)
    print(f"{digest(wheel)}  {wheel}")
