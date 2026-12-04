"""Only committed snapshot files appear in the local recovery inventory."""

from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3

import pytest

from tests.helpers.cli_loader import load_script


def test_default_snapshots_with_same_clock_stay_separate_and_restorable(tmp_path, monkeypatch, capsys):
    backup = load_script("odysseus-backup")
    source = tmp_path / "source"
    source.mkdir()
    backups = tmp_path / "backups"
    monkeypatch.setattr(backup, "_DATA_DIR", source)
    monkeypatch.setattr(backup, "_BACKUP_DIR", backups)

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 3, 10, 11, 12, tzinfo=tz)

    monkeypatch.setattr(backup, "datetime", FixedClock)
    parser = backup._build_parser()

    def invoke(*args):
        assert backup.run(parser, argv=list(args)) == 0
        return json.loads(capsys.readouterr().out)

    with closing(sqlite3.connect(source / "app.db")) as db:
        db.execute("CREATE TABLE fixture (value TEXT)")
        db.execute("INSERT INTO fixture VALUES ('first committed state')")
        db.commit()
        first = Path(invoke("snapshot")["path"])
        db.execute("UPDATE fixture SET value = 'second committed state'")
        db.commit()
        second = Path(invoke("snapshot")["path"])

    assert first != second
    assert {entry["path"] for entry in invoke("list")} == {str(first), str(second)}

    for index, (archive, expected) in enumerate([
        (first, "first committed state"), (second, "second committed state"),
    ]):
        assert invoke("verify", str(archive))["ok"]
        restored = tmp_path / f"restore-{index}"
        monkeypatch.setattr(backup, "_DATA_DIR", restored)
        check = invoke("restore", str(archive), "--check")
        assert check["restored"] is False and check["sqlite_databases_checked"] == 1
        assert not restored.exists()
        assert invoke("restore", str(archive), "--yes", "--writer-stopped")["ok"]
        with closing(sqlite3.connect(restored / "app.db")) as db:
            assert db.execute("SELECT value FROM fixture").fetchone() == (expected,)

    with closing(sqlite3.connect(source / "app.db")) as db:
        assert db.execute("SELECT value FROM fixture").fetchone() == ("second committed state",)


def test_backup_inventory_excludes_unpublished_and_non_archive_files(tmp_path, monkeypatch, capsys):
    backup = load_script("odysseus-backup")
    monkeypatch.setattr(backup, "_BACKUP_DIR", tmp_path)
    for name, modified in [
        ("legacy.tar.gz", 100), ("custom.tgz", 200), (".snapshot.tgz.ending.partial", 500),
        ("operational-note.txt", 600), (".not-yet-published.tar.gz", 700),
    ]:
        item = tmp_path / name
        item.write_text("synthetic inventory fixture", encoding="utf-8")
        os.utime(item, (modified, modified))
    (tmp_path / "nested.tar.gz").mkdir()
    link = tmp_path / "alias.tgz"
    try:
        link.symlink_to(tmp_path / "legacy.tar.gz")
    except (OSError, NotImplementedError):
        pass

    assert backup.run(backup._build_parser(), argv=["list"]) == 0
    assert [record["name"] for record in json.loads(capsys.readouterr().out)] == [
        "custom.tgz", "legacy.tar.gz",
    ]
    assert (tmp_path / ".snapshot.tgz.ending.partial").is_file()

    # A regular file with the right suffix is only a candidate, not a
    # verified archive or permission to activate a restore.
    parser = backup._build_parser()
    with pytest.raises(SystemExit):
        backup.cmd_verify(parser.parse_args(["verify", str(tmp_path / "custom.tgz")]))
    assert "tarball is corrupt" in capsys.readouterr().err
