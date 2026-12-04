"""Verify built mnerys-cli distributions against a Mnerys release tag.

Mnerys keeps one unified release version: the semantic-release Git tag
(``vX.Y.Z``) is the only authority. This script reads the core metadata of
every wheel and sdist in a distribution directory and requires its name,
version, filename and metadata root to match the release identity. A
mismatched build must be rejected before attachment to the GitHub Release. The release workflow and the packaging regression tests
share this implementation.
"""

from __future__ import annotations

import argparse
import email
import re
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import NoReturn

RELEASE_TAG = re.compile(r"v(?P<version>[0-9]+\.[0-9]+\.[0-9]+)")
DISTRIBUTION_NAME = "mnerys-cli"
ARTIFACT_NAME = "mnerys_cli"


def _fail(message: str) -> NoReturn:
    print(f"error: {message}", file=sys.stderr)
    raise SystemExit(1)


def tag_version(tag: str) -> str:
    match = RELEASE_TAG.fullmatch(tag)
    if not match:
        _fail(f"release tag {tag!r} is not a strict 'vX.Y.Z' tag")
    return match.group("version")


def core_identity(data: bytes, label: str) -> tuple[str, str]:
    message = email.message_from_bytes(data)
    name = message.get_all("Name", [])
    version = message.get_all("Version", [])
    if len(name) > 1 or len(version) > 1:
        _fail(f"{label} has ambiguous Name or Version fields")
    if not version or not version[0].strip():
        _fail(f"{label} carries no Version field")
    return name[0].strip() if name else "", version[0].strip()


def wheel_core_version(path: Path, stem: str) -> tuple[str, str]:
    # This project builds a single universal wheel, not platform variants.
    if path.name != f"{stem}-py3-none-any.whl":
        _fail(f"{path.name}: expected wheel filename {stem}-py3-none-any.whl")
    with zipfile.ZipFile(path) as archive:
        members = [entry for entry in archive.infolist()
                   if entry.filename.endswith(".dist-info/METADATA")]
        if len(members) != 1 or members[0].filename != f"{stem}.dist-info/METADATA":
            _fail(f"{path.name}: expected exactly one {stem}.dist-info/METADATA member")
        return core_identity(archive.read(members[0]), f"{path.name}: wheel metadata")


def sdist_core_version(path: Path, stem: str) -> tuple[str, str]:
    if path.name != f"{stem}.tar.gz":
        _fail(f"{path.name}: expected sdist filename {stem}.tar.gz")
    with tarfile.open(path, "r:gz") as archive:
        members = [entry for entry in archive
                   if entry.name.count("/") == 1 and entry.name.endswith("/PKG-INFO")]
        if len(members) != 1 or not members[0].isfile() or members[0].name != f"{stem}/PKG-INFO":
            _fail(f"{path.name}: expected exactly one {stem}/PKG-INFO file")
        reader = archive.extractfile(members[0])
        if reader is None:
            _fail(f"{path.name}: PKG-INFO member is not readable")
        with reader:
            return core_identity(reader.read(), f"{path.name}: sdist PKG-INFO")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Verify that built mnerys-cli distributions match a "
            "Mnerys release tag."
        ),
    )
    parser.add_argument("--tag", required=True, help="release tag, e.g. v0.14.1")
    parser.add_argument("--dist-dir", required=True, type=Path)
    parser.add_argument(
        "--require-sdist", action="store_true",
        help="fail when the directory contains no source distribution",
    )
    args = parser.parse_args(argv)

    expected = tag_version(args.tag)
    stem = f"{ARTIFACT_NAME}-{expected}"
    dist_dir = args.dist_dir
    if not dist_dir.is_dir():
        _fail(f"distribution directory {dist_dir} does not exist")

    wheels = sorted(dist_dir.glob("*.whl"))
    sdists = sorted(dist_dir.glob("*.tar.gz"))
    if not wheels:
        _fail(f"{dist_dir} contains no wheel")
    if args.require_sdist and not sdists:
        _fail(f"{dist_dir} contains no sdist and --require-sdist was set")

    failures: list[str] = []
    for wheel in wheels:
        name, version = wheel_core_version(wheel, stem)
        if name != DISTRIBUTION_NAME:
            failures.append(f"{wheel.name}: wheel metadata Name is {name!r}")
        if version != expected:
            failures.append(
                f"{wheel.name}: wheel metadata Version {version!r} != {expected!r}",
            )
        elif name == DISTRIBUTION_NAME:
            print(f"ok: {wheel.name}: Version {version}")
    for sdist in sdists:
        name, version = sdist_core_version(sdist, stem)
        if name != DISTRIBUTION_NAME:
            failures.append(f"{sdist.name}: sdist PKG-INFO Name is {name!r}")
        if version != expected:
            failures.append(
                f"{sdist.name}: sdist PKG-INFO Version {version!r} != {expected!r}",
            )
        elif name == DISTRIBUTION_NAME:
            print(f"ok: {sdist.name}: Version {version}")

    if failures:
        for failure in failures:
            print(f"error: {failure}", file=sys.stderr)
        return 1
    print(
        f"verified: {len(wheels)} wheel(s) and {len(sdists)} sdist(s) "
        f"match release {args.tag} (version {expected})",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
