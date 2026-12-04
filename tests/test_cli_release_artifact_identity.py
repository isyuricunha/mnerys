"""The release verifier checks the complete built artifact identity."""

import io
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest


VERIFIER = Path(__file__).resolve().parents[1] / "scripts" / "verify_cli_release.py"
METADATA = b"Metadata-Version: 2.1\nName: mnerys-cli\nVersion: 0.14.1\n"


@pytest.mark.parametrize("case", [
    "wheel_filename", "wheel_root", "wheel_multiple_metadata", "wheel_duplicate_header",
    "sdist_filename", "sdist_root", "sdist_multiple_metadata", "sdist_duplicate_header",
])
def test_verifier_rejects_contradictory_artifact_identity(tmp_path, case):
    wheel_id = "mnerys_cli-0.14.0" if case == "wheel_filename" else "mnerys_cli-0.14.1"
    wheel_root = "mnerys_cli-0.14.0" if case == "wheel_root" else "mnerys_cli-0.14.1"
    with zipfile.ZipFile(tmp_path / f"{wheel_id}-py3-none-any.whl", "w") as wheel:
        wheel.writestr(f"{wheel_root}.dist-info/METADATA",
                       METADATA + (b"Version: 0.14.0\n" if case == "wheel_duplicate_header" else b""))
        if case == "wheel_multiple_metadata":
            wheel.writestr("another_project-0.14.1.dist-info/METADATA", METADATA)

    source_id = "mnerys_cli-0.14.0" if case == "sdist_filename" else "mnerys_cli-0.14.1"
    source_root = "mnerys_cli-0.14.0" if case == "sdist_root" else "mnerys_cli-0.14.1"
    with tarfile.open(tmp_path / f"{source_id}.tar.gz", "w:gz") as source:
        def add(name, metadata):
            info = tarfile.TarInfo(name)
            info.size = len(metadata)
            source.addfile(info, io.BytesIO(metadata))

        add(f"{source_root}/PKG-INFO",
            METADATA + (b"Version: 0.14.0\n" if case == "sdist_duplicate_header" else b""))
        if case == "sdist_multiple_metadata":
            add("another_project-0.14.1/PKG-INFO", METADATA)

    result = subprocess.run(
        [sys.executable, str(VERIFIER), "--tag", "v0.14.1",
         "--dist-dir", str(tmp_path), "--require-sdist"],
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 1
    assert result.stderr.startswith("error: ")
    assert "verified:" not in result.stdout
