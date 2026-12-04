"""The native backup CLI can prove staged SQLite integrity without activating it."""

import gzip
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tarfile

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/odysseus-backup"


@pytest.mark.parametrize("corrupt", (False, True), ids=("valid", "corrupt-sqlite"))
def test_restore_check_validates_private_copy_and_leaves_live_data_unchanged(tmp_path, corrupt):
    live = tmp_path / "live"
    live.mkdir()
    (live / "keep.txt").write_text("keep this running data", encoding="utf-8")
    database = tmp_path / "fixture.db"
    if corrupt:
        database.write_bytes(b"ordinary test bytes; this is not a SQLite database")
    else:
        with sqlite3.connect(database) as db:
            db.execute("CREATE TABLE shelf (label TEXT)")
            db.execute("INSERT INTO shelf VALUES ('garden')")
    archive = tmp_path / "fixture.tgz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(database, arcname="data/app.db", recursive=False)
    environment = {**os.environ, "ODYSSEUS_DATA_DIR": str(live)}
    verified = subprocess.run([sys.executable, str(SCRIPT), "verify", str(archive)],
                              capture_output=True, text=True, env=environment, cwd=tmp_path, timeout=15)
    assert verified.returncode == 0 and json.loads(verified.stdout)["ok"] is True
    staged = subprocess.run([sys.executable, str(SCRIPT), "restore", str(archive), "--check"],
                            capture_output=True, text=True, env=environment, cwd=tmp_path, timeout=15)
    if corrupt:
        assert staged.returncode != 0
        assert "current data is unchanged" in staged.stderr
    else:
        assert staged.returncode == 0, staged.stderr
        report = json.loads(staged.stdout)
        assert report["ok"] and report["restored"] is False and report["sqlite_databases_checked"] == 1
        conflicting = subprocess.run(
            [sys.executable, str(SCRIPT), "restore", str(archive), "--check", "--yes", "--writer-stopped"],
            capture_output=True, text=True, env=environment, cwd=tmp_path, timeout=15,
        )
        assert conflicting.returncode != 0 and "use --check by itself" in conflicting.stderr
    assert (live / "keep.txt").read_text(encoding="utf-8") == "keep this running data"
    assert not (live / "app.db").exists()
    assert not list(tmp_path.glob("live.before-restore-*"))
    assert not list(tmp_path.glob(".mnerys-restore-*"))


@pytest.mark.parametrize("child_first", (False, True))
def test_verify_rejects_regular_file_used_as_directory(tmp_path, child_first):
    # The gzip and tar headers are sound, but no filesystem can stage
    # these two regular members as the same tree.
    archive = tmp_path / "fixture.tgz"
    entries = ["data/collection", "data/collection/note.txt"]
    with tarfile.open(archive, "w:gz") as tar:
        for name in reversed(entries) if child_first else entries:
            member = tarfile.TarInfo(name)
            member.size = 1
            tar.addfile(member, io.BytesIO(b"x"))
    environment = {**os.environ, "ODYSSEUS_DATA_DIR": str(tmp_path / "live")}
    for args in (("verify", str(archive)), ("restore", str(archive), "--check")):
        result = subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True,
                                text=True, env=environment, cwd=tmp_path, timeout=15)
        assert result.returncode != 0
        assert "regular file used as a directory" in result.stderr
        assert not result.stdout
    assert not (tmp_path / "live").exists()
    assert not list(tmp_path.glob(".mnerys-restore-*"))


@pytest.mark.parametrize("explicit_parent", (False, True))
def test_verify_accepts_implicit_and_out_of_order_directories(tmp_path, explicit_parent):
    archive = tmp_path / "fixture.tgz"
    with tarfile.open(archive, "w:gz") as tar:
        member = tarfile.TarInfo("data/collection/notes/note.txt")
        member.size = 1
        tar.addfile(member, io.BytesIO(b"x"))
        if explicit_parent:
            directory = tarfile.TarInfo("data/collection")
            directory.type = tarfile.DIRTYPE
            tar.addfile(directory)
    environment = {**os.environ, "ODYSSEUS_DATA_DIR": str(tmp_path / "live")}
    for args in (("verify", str(archive)), ("restore", str(archive), "--check")):
        result = subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True,
                                text=True, env=environment, cwd=tmp_path, timeout=15)
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["ok"] is True
    assert not (tmp_path / "live").exists()


@pytest.mark.parametrize("interruption", ("missing-terminator", "single-end-block", "extra-data"))
def test_incomplete_native_archive_does_not_pass_verification_or_restore(tmp_path, interruption):
    live = tmp_path / "live"
    live.mkdir()
    expected = {"first.txt": b"first saved note", "second.txt": b"second saved note"}
    for name, contents in expected.items():
        (live / name).write_bytes(contents)

    def invoke(*args):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args], capture_output=True, text=True,
            env={**os.environ, "ODYSSEUS_DATA_DIR": str(live)}, cwd=tmp_path, timeout=15,
        )

    good = tmp_path / "known-good.tgz"
    snapshot = invoke("snapshot", "--out", str(good))
    assert snapshot.returncode == 0, snapshot.stderr
    original_bytes = good.read_bytes()
    raw = gzip.decompress(original_bytes)
    with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
        first, second = tar.getmembers()
        assert first.name.endswith("first.txt") and second.name.endswith("second.txt")
        prefix = raw[:second.offset]
    block = bytes(tarfile.BLOCKSIZE)
    if interruption == "missing-terminator":
        broken_bytes = prefix
    elif interruption == "single-end-block":
        broken_bytes = prefix + block
    else:
        broken_bytes = raw + b"unrecorded transfer data"
    bad = tmp_path / "interrupted.tgz"
    bad.write_bytes(gzip.compress(broken_bytes))
    assert gzip.decompress(bad.read_bytes()) == broken_bytes

    for command, flags in (
        ("verify", ()), ("restore", ("--check",)),
        ("restore", ("--yes", "--writer-stopped")),
    ):
        result = invoke(command, str(bad), *flags)
        assert result.returncode != 0
        assert not result.stdout
        expected_error = "missing end-of-archive" if interruption != "extra-data" else "unexpected data"
        assert expected_error in result.stderr
        if command == "restore":
            assert "current data is unchanged" in result.stderr
        assert {file.name: file.read_bytes() for file in live.iterdir()} == expected
        assert good.read_bytes() == original_bytes
        assert not list(tmp_path.glob("live.before-restore-*"))
        assert not list(tmp_path.glob(".mnerys-restore-*"))

    verified = invoke("verify", str(good))
    assert verified.returncode == 0 and json.loads(verified.stdout)["members"] == 2
    staged = invoke("restore", str(good), "--check")
    assert staged.returncode == 0 and json.loads(staged.stdout)["restored"] is False
