"""The native backup CLI can prove staged SQLite integrity without activating it."""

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
