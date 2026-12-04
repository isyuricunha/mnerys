"""The native backup CLI can prove staged SQLite integrity without activating it."""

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
