import io
import os
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.helpers.cli_loader import load_script


def _load_backup_cli():
    return load_script("odysseus-backup")


def _patch_repo(module, monkeypatch, root: Path):
    monkeypatch.setattr(module, "_REPO_ROOT", root)
    monkeypatch.setattr(module, "_DATA_DIR", root / "data")


def _restore_args(path: Path):
    return SimpleNamespace(path=str(path), yes=True, writer_stopped=True, pretty=False)


def _verify_args(path: Path):
    return SimpleNamespace(path=str(path), pretty=False)


def test_backup_entry_skips_files_that_disappear():
    backup = _load_backup_cli()

    class Vanished:
        name = "gone.tar.gz"

        def stat(self, *, follow_symlinks):
            assert not follow_symlinks
            raise FileNotFoundError("gone")

        def __str__(self):
            return "backups/gone.tar.gz"

    assert backup._backup_entry(Vanished()) is None


def test_backup_list_sorts_by_captured_mtime(monkeypatch):
    backup = _load_backup_cli()
    first = SimpleNamespace(name="older.tar.gz")
    second = SimpleNamespace(name="newer.tar.gz")
    monkeypatch.setattr(backup, "_BACKUP_DIR", SimpleNamespace(
        is_dir=lambda: True,
        iterdir=lambda: [first, second],
    ))
    monkeypatch.setattr(backup, "_backup_entry", lambda p: {
        "name": p.name,
        "modified": "2026-10-25T01:45:00" if p is first else "2026-10-25T01:15:00",
        "_mtime": 100 if p is first else 200,
    })
    seen = []
    monkeypatch.setattr(backup, "emit", lambda payload, args: seen.append(payload))

    backup.cmd_list(SimpleNamespace(pretty=False))

    assert [entry["name"] for entry in seen[0]] == ["newer.tar.gz", "older.tar.gz"]
    assert all("_mtime" not in entry for entry in seen[0])


def test_snapshot_rejects_output_inside_data_dir(tmp_path, monkeypatch):
    backup = _load_backup_cli()
    repo = tmp_path / "repo"
    data = repo / "data"
    data.mkdir(parents=True)
    _patch_repo(backup, monkeypatch, repo)

    with pytest.raises(SystemExit):
        backup._reject_output_inside_data(data / "self.tar.gz")


def test_restore_rejects_symlink_escape(tmp_path, monkeypatch):
    backup = _load_backup_cli()
    repo = tmp_path / "repo"
    data = repo / "data"
    outside = tmp_path / "outside"
    data.mkdir(parents=True)
    outside.mkdir()
    (data / "keep.txt").write_text("still here", encoding="utf-8")
    _patch_repo(backup, monkeypatch, repo)

    tar_path = tmp_path / "malicious.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tar:
        data_dir = tarfile.TarInfo("data")
        data_dir.type = tarfile.DIRTYPE
        tar.addfile(data_dir)

        link = tarfile.TarInfo("data/link")
        link.type = tarfile.SYMTYPE
        link.linkname = str(outside)
        tar.addfile(link)

        payload = b"escaped"
        escaped = tarfile.TarInfo("data/link/pwned.txt")
        escaped.size = len(payload)
        tar.addfile(escaped, io.BytesIO(payload))

    with pytest.raises(SystemExit):
        backup.cmd_restore(_restore_args(tar_path))

    assert not (outside / "pwned.txt").exists()
    assert (data / "keep.txt").read_text(encoding="utf-8") == "still here"


def test_verify_rejects_symlink_escape(tmp_path):
    backup = _load_backup_cli()

    tar_path = tmp_path / "malicious.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tar:
        link = tarfile.TarInfo("data/link")
        link.type = tarfile.SYMTYPE
        link.linkname = "/tmp"
        tar.addfile(link)

    with pytest.raises(SystemExit):
        backup.cmd_verify(_verify_args(tar_path))


def test_restore_rejects_hardlink_entries(tmp_path, monkeypatch):
    backup = _load_backup_cli()
    repo = tmp_path / "repo"
    (repo / "data").mkdir(parents=True)
    _patch_repo(backup, monkeypatch, repo)

    tar_path = tmp_path / "hardlink.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tar:
        link = tarfile.TarInfo("data/hardlink")
        link.type = tarfile.LNKTYPE
        link.linkname = "../outside.txt"
        tar.addfile(link)

    with pytest.raises(SystemExit):
        backup.cmd_restore(_restore_args(tar_path))


def test_restore_extracts_regular_files_without_extractall(tmp_path, monkeypatch):
    backup = _load_backup_cli()
    repo = tmp_path / "repo"
    data = repo / "data"
    data.mkdir(parents=True)
    (data / "old.txt").write_text("old", encoding="utf-8")
    _patch_repo(backup, monkeypatch, repo)

    tar_path = tmp_path / "valid.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tar:
        folder = tarfile.TarInfo("data/nested")
        folder.type = tarfile.DIRTYPE
        tar.addfile(folder)

        payload = b"new"
        item = tarfile.TarInfo("data/nested/new.txt")
        item.size = len(payload)
        tar.addfile(item, io.BytesIO(payload))

    backup.cmd_restore(_restore_args(tar_path))

    assert (repo / "data" / "nested" / "new.txt").read_text(encoding="utf-8") == "new"
    assert not (repo / "data" / "old.txt").exists()
    assert list(repo.glob("data.before-restore-*"))


def test_corrupt_archive_extra_file_does_not_replace_working_data(tmp_path, monkeypatch):
    backup = _load_backup_cli()
    repo = tmp_path / "repo"
    data = repo / "data"
    data.mkdir(parents=True)
    (data / "existing.txt").write_text("Current data.")
    _patch_repo(backup, monkeypatch, repo)
    archive = tmp_path / "restore.tgz"
    with tarfile.open(archive, "w:gz") as tar:
        for name in ("first.txt", "next.txt"):
            content = b"Archived"
            member = tarfile.TarInfo(f"data/{name}")
            member.size = len(content)
            tar.addfile(member, io.BytesIO(content))

    copy = backup.shutil.copyfileobj
    calls = 0

    def fail_on_second_file(src, dst):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("isolated read failure")
        copy(src, dst)

    monkeypatch.setattr(backup.shutil, "copyfileobj", fail_on_second_file)
    with pytest.raises(SystemExit):
        backup.cmd_restore(_restore_args(archive))
    assert (data / "existing.txt").read_text() == "Current data."
    assert not (data / "first.txt").exists()
    assert not list(repo.glob("data.before-restore-*"))



def test_restore_requires_stop_acknowledgment_and_rolls_back_failed_activation(tmp_path, monkeypatch):
    backup = _load_backup_cli()
    repo = tmp_path / "repo"
    data = repo / "data"
    data.mkdir(parents=True)
    (data / "existing.txt").write_text("Current data.")
    _patch_repo(backup, monkeypatch, repo)
    archive = tmp_path / "restore.tgz"
    with tarfile.open(archive, "w:gz") as tar:
        payload = b"New data."
        member = tarfile.TarInfo("data/archived.txt")
        member.size = len(payload)
        tar.addfile(member, io.BytesIO(payload))
    args = _restore_args(archive)
    with pytest.raises(SystemExit):
        backup.cmd_restore(SimpleNamespace(path=args.path, yes=True, writer_stopped=False))
    assert (data / "existing.txt").read_text() == "Current data."
    rename = backup.os.rename

    def fail_install(src, dst):
        if Path(dst) == data and Path(src).parent.name.startswith(".mnerys-restore-"):
            raise OSError("isolated activation failure")
        return rename(src, dst)

    monkeypatch.setattr(backup.os, "rename", fail_install)
    with pytest.raises(SystemExit):
        backup.cmd_restore(args)
    assert (data / "existing.txt").read_text() == "Current data."
    assert not (data / "archived.txt").exists()
    assert not list(repo.glob("data.before-restore-*")) and not list(repo.glob(".mnerys-restore-*"))


def test_backup_binary_moves_between_custom_data_directories(tmp_path):
    source = tmp_path / "source-data"
    target = tmp_path / "restored-data"
    source.mkdir()
    (source / "settings.json").write_text('{"mode": "fixture"}')
    archive = tmp_path / "snapshot.tgz"
    script = Path(__file__).resolve().parents[1] / "scripts" / "odysseus-backup"

    def invoke(data, *args):
        result = subprocess.run([sys.executable, str(script), *args], cwd=tmp_path,
                                env={**os.environ, "ODYSSEUS_DATA_DIR": str(data)},
                                capture_output=True, text=True, timeout=20)
        assert result.returncode == 0, result.stderr

    invoke(source, "snapshot", "--out", str(archive))
    invoke(target, "verify", str(archive))
    invoke(target, "restore", str(archive), "--yes", "--writer-stopped")
    assert (target / "settings.json").read_text() == '{"mode": "fixture"}'
    assert (source / "settings.json").read_text() == '{"mode": "fixture"}'


def test_snapshot_round_trips_committed_wal_without_copying_sidecars(tmp_path):
    import sqlite3

    source = tmp_path / "source-data"
    target = tmp_path / "restored-data"
    source.mkdir()
    archive = tmp_path / "snapshot.tgz"
    script = Path(__file__).resolve().parents[1] / "scripts" / "odysseus-backup"

    def invoke(data, *args):
        result = subprocess.run([sys.executable, str(script), *args], cwd=tmp_path,
                                env={**os.environ, "ODYSSEUS_DATA_DIR": str(data)},
                                capture_output=True, text=True, timeout=20)
        assert result.returncode == 0, result.stderr

    live = sqlite3.connect(source / "app.db")
    try:
        live.execute("PRAGMA journal_mode=WAL")
        live.execute("CREATE TABLE fixture (value TEXT)")
        live.execute("INSERT INTO fixture VALUES ('committed')")
        live.commit()
        live.execute("BEGIN IMMEDIATE")
        live.execute("INSERT INTO fixture VALUES ('in flight')")
        assert (source / "app.db-wal").is_file()
        invoke(source, "snapshot", "--out", str(archive))
        with tarfile.open(archive, "r:gz") as tar:
            assert tar.getnames() == ["data/app.db"]
        invoke(target, "restore", str(archive), "--yes", "--writer-stopped")
        with sqlite3.connect(target / "app.db") as restored:
            assert restored.execute("PRAGMA quick_check").fetchone() == ("ok",)
            assert restored.execute("SELECT value FROM fixture").fetchall() == [("committed",)]
        assert live.execute("SELECT value FROM fixture").fetchall() == [("committed",), ("in flight",)]
    finally:
        live.close()


def test_corrupt_native_database_does_not_replace_last_good_snapshot(tmp_path):
    source = tmp_path / "source-data"
    source.mkdir()
    (source / "app.db").write_bytes(b"Unusable database fixture.")
    archive = tmp_path / "snapshot.tgz"
    archive.write_bytes(b"previous verified archive fixture")
    script = Path(__file__).resolve().parents[1] / "scripts" / "odysseus-backup"
    result = subprocess.run([sys.executable, str(script), "snapshot", "--out", str(archive)], cwd=tmp_path,
                            env={**os.environ, "ODYSSEUS_DATA_DIR": str(source)},
                            capture_output=True, text=True, timeout=20)
    assert result.returncode != 0
    assert archive.read_bytes() == b"previous verified archive fixture"
    assert not list(tmp_path.glob(".snapshot.tgz.*.partial"))


def test_verify_checks_gzip_trailer_and_failed_restore_keeps_old_database(tmp_path, monkeypatch):
    backup = _load_backup_cli()
    repo = tmp_path / "repo"
    data = repo / "data"
    data.mkdir(parents=True)
    (data / "existing.txt").write_text("keep")
    _patch_repo(backup, monkeypatch, repo)
    archive = tmp_path / "fixture.tgz"
    with tarfile.open(archive, "w:gz") as tar:
        content = b"Valid member contents"
        member = tarfile.TarInfo("data/document.txt")
        member.size = len(content)
        tar.addfile(member, io.BytesIO(content))
    original = archive.read_bytes()
    archive.write_bytes(original[:-8] + bytes([original[-8] ^ 1]) + original[-7:])
    with pytest.raises(SystemExit):
        backup.cmd_verify(_verify_args(archive))
    with pytest.raises(SystemExit):
        backup.cmd_restore(_restore_args(archive))
    assert (data / "existing.txt").read_text() == "keep"
    assert not (data / "document.txt").exists()


def test_real_snapshot_uses_private_file_and_round_trips_hardlinked_content(tmp_path):
    import stat

    source = tmp_path / "source-data"
    target = tmp_path / "restored-data"
    source.mkdir()
    (source / "plain.db").write_text("This upload is not SQLite.")
    try:
        os.link(source / "plain.db", source / "copy.db")
    except OSError:
        pytest.skip("Hard links are unavailable on this test filesystem")
    archive = tmp_path / "snapshot.tgz"
    script = Path(__file__).resolve().parents[1] / "scripts" / "odysseus-backup"

    def invoke(data, *args):
        result = subprocess.run([sys.executable, str(script), *args], cwd=tmp_path,
                                env={**os.environ, "ODYSSEUS_DATA_DIR": str(data)},
                                capture_output=True, text=True, timeout=20)
        assert result.returncode == 0, result.stderr

    invoke(source, "snapshot", "--out", str(archive))
    if os.name == "posix":
        assert stat.S_IMODE(archive.stat().st_mode) == 0o600
    invoke(target, "verify", str(archive))
    invoke(target, "restore", str(archive), "--yes", "--writer-stopped")
    assert (target / "plain.db").read_text() == (target / "copy.db").read_text() == "This upload is not SQLite."


def test_partial_archive_write_does_not_replace_previous_archive(tmp_path, monkeypatch):
    backup = _load_backup_cli()
    repo = tmp_path / "repo"
    data = repo / "data"
    data.mkdir(parents=True)
    (data / "first.txt").write_text("first")
    (data / "second.txt").write_text("second")
    _patch_repo(backup, monkeypatch, repo)
    archive = tmp_path / "stable.tgz"
    archive.write_bytes(b"previous archive")
    add = backup.tarfile.TarFile.addfile

    def fail_writing_second(tar, item, contents=None):
        if item.name == "data/second.txt":
            raise OSError("isolated archive write failure")
        return add(tar, item, contents)

    monkeypatch.setattr(backup.tarfile.TarFile, "addfile", fail_writing_second)
    with pytest.raises(SystemExit):
        backup.cmd_snapshot(SimpleNamespace(
            out=str(archive), include_research=False, include_attachments=False, pretty=False,
        ))
    assert archive.read_bytes() == b"previous archive"
    assert not list(tmp_path.glob(".stable.tgz.*.partial"))


@pytest.mark.skipif(os.name != "posix", reason="Directory descriptor durability is a POSIX check")
def test_snapshot_and_restore_sync_publication_directories(tmp_path, monkeypatch):
    import stat

    backup = _load_backup_cli()
    repo = tmp_path / "repo"
    data = repo / "data"
    (data / "sub").mkdir(parents=True)
    (data / "sub" / "saved.txt").write_text("Saved fixture")
    _patch_repo(backup, monkeypatch, repo)
    archive = tmp_path / "restore.tgz"
    original_sync = os.fsync
    synchronized = []

    def track_sync(fd):
        synchronized.append("directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file")
        original_sync(fd)

    monkeypatch.setattr(backup.os, "fsync", track_sync)
    backup.cmd_snapshot(SimpleNamespace(out=str(archive), include_research=False,
                                        include_attachments=False, pretty=False))
    assert archive.is_file()
    assert synchronized[-2:] == ["file", "directory"]
    synchronized.clear()
    (data / "sub" / "saved.txt").write_text("Newer fixture")
    backup.cmd_restore(_restore_args(archive))
    assert (data / "sub" / "saved.txt").read_text() == "Saved fixture"
    assert ["file", "directory"] == synchronized[:2]
    assert synchronized[-1] == "directory"
    assert (next(repo.glob("data.before-restore-*")) / "data/sub/saved.txt").read_text() == "Newer fixture"


@pytest.mark.skipif(os.name != "posix", reason="Directory descriptor durability is a POSIX check")
def test_restore_reports_uncertain_activation_without_discarding_prior_data(tmp_path, monkeypatch, capsys):
    backup = _load_backup_cli()
    repo = tmp_path / "repo"
    data = repo / "data"
    data.mkdir(parents=True)
    (data / "existing.txt").write_text("Current fixture")
    _patch_repo(backup, monkeypatch, repo)
    archive = tmp_path / "restore.tgz"
    with tarfile.open(archive, "w:gz") as tar:
        payload = b"Archived fixture"
        member = tarfile.TarInfo("data/archived.txt")
        member.size = len(payload)
        tar.addfile(member, io.BytesIO(payload))

    original_sync = backup._sync_directory

    def sync(path):
        if path == repo and (data / "archived.txt").is_file():
            raise OSError("isolated directory sync failure")
        original_sync(path)

    monkeypatch.setattr(backup, "_sync_directory", sync)
    with pytest.raises(SystemExit):
        backup.cmd_restore(_restore_args(archive))
    output = capsys.readouterr()
    assert "restore activated but directory sync was not confirmed" in output.err.lower()
    assert "current data is unchanged" not in output.err.lower()
    assert (data / "archived.txt").read_text() == "Archived fixture"
    assert (next(repo.glob("data.before-restore-*")) / "data/existing.txt").read_text() == "Current fixture"
    assert not list(repo.glob(".mnerys-restore-*"))


@pytest.mark.skipif(os.name != "posix", reason="Directory descriptor durability is a POSIX check")
def test_snapshot_reports_uncertain_publication_after_directory_sync_error(tmp_path, monkeypatch, capsys):
    backup = _load_backup_cli()
    repo = tmp_path / "repo"
    data = repo / "data"
    data.mkdir(parents=True)
    (data / "existing.txt").write_text("Current fixture")
    _patch_repo(backup, monkeypatch, repo)
    archive = tmp_path / "stable.tgz"
    archive.write_bytes(b"Previous fixture")

    def sync(_path):
        raise OSError("isolated directory sync failure")

    monkeypatch.setattr(backup, "_sync_directory", sync)
    with pytest.raises(SystemExit):
        backup.cmd_snapshot(SimpleNamespace(out=str(archive), include_research=False,
                                            include_attachments=False, pretty=False))
    output = capsys.readouterr()
    assert "snapshot published but directory sync was not confirmed" in output.err
    assert "previous archive unchanged" not in output.err
    backup.cmd_verify(_verify_args(archive))
    assert not list(tmp_path.glob(".stable.tgz.*.partial"))
