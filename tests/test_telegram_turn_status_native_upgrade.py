"""Stopped-writer upgrade/rollback across the Telegram status schema change."""

from contextlib import contextmanager
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys

import pytest
from sqlalchemy.engine import URL

from tests.helpers.accounts import new_fixture_password
from tests.test_mnerys_pg17_native_recovery import _child_env
from tests.test_mnerys_pg17_restore_drill import _native_cli

ROOT = Path(__file__).resolve().parents[1]
BASE = "d39145c0bc9243a42b1686a44884a336b2757c10"
MIGRATION = ROOT / "scripts/migrations/telegram_turn_status_v1.py"
NATIVE = """
import os
import socket
import sys

def refuse_network(*args, **kwargs):
    raise OSError("Network disabled except for the scenario's native DB driver")

socket.socket.connect = refuse_network
socket.socket.connect_ex = refuse_network
socket.create_connection = refuse_network

from fastapi.testclient import TestClient
from sqlalchemy import inspect
from app import app
from core.database import ChatMessage, Session, SessionLocal, TelegramReplyTarget, engine

phase = sys.argv[1]
credentials = {"username":"telegram-upgrade-owner", "password":os.environ["FIXTURE_PASSWORD"]}
headers = {"Origin":"http://fixture", "Sec-Fetch-Site":"same-origin"}
turn_id = "legacy-telegram-turn"
answer = "Legacy persisted reply."
owner = credentials["username"]
expects_origin = phase == "upgraded"

with TestClient(app, base_url="http://fixture") as browser:
    if phase == "seed":
        assert browser.post("/api/auth/setup", headers=headers, json=credentials).status_code == 200
    assert browser.post("/api/auth/login", headers=headers, json=credentials).status_code == 200
    if phase == "seed":
        with SessionLocal.begin() as db:
            db.add(Session(id="legacy-chat", owner=owner, incarnation_id="legacy-epoch",
                           name="Legacy Telegram conversation", model="inert",
                           endpoint_url="http://127.0.0.1:9/v1"))
            db.flush()
            db.add(ChatMessage(id="legacy-answer", session_id="legacy-chat", role="assistant", content=answer))
        records = app.state.gateway_turn_records
        records.open_turn(turn_id=turn_id, owner=owner, session_id="legacy-chat",
                          incarnation_id="legacy-epoch", policy_version="web-recovery-v1")
        assert records.finalize_with_event(
            turn_id=turn_id, owner=owner, status="completed", kind="turn.completed",
            payload={"assistant_receipt": "legacy-answer"},
        )
        with SessionLocal.begin() as db:
            db.add(TelegramReplyTarget(turn_id=turn_id, chat_id=8, bot_id=7, update_id=9,
                                       message_date=123, link_id="legacy-link", delivery_status="sent"))
    seen = browser.get("/api/v1/turns/" + turn_id + "/saved-view")
    assert seen.status_code == 200
    assert seen.json() == {"turn_id":turn_id, "status":"completed", "text":answer}
    html = browser.get("/turns/" + turn_id)
    assert html.status_code == 200 and answer in html.text
    assert ("inbound_message_id" in {c["name"] for c in inspect(engine).get_columns(
        "telegram_reply_targets"
    )}) == expects_origin
    with SessionLocal() as db:
        row = db.get(TelegramReplyTarget, turn_id)
        assert (row.bot_id, row.chat_id, row.update_id, row.link_id, row.delivery_status) == (
            7, 8, 9, "legacy-link", "sent"
        )
        if expects_origin:
            assert row.inbound_message_id is None
"""


def _run(args, env, where):
    return subprocess.run([sys.executable, *args], env=env, cwd=where, capture_output=True, timeout=75)


def _expect(result, code, label):
    assert result.returncode == code, f"{label} failed (exit {result.returncode})"


@pytest.fixture
def old_source(tmp_path):
    if os.environ.get("MNERYS_TELEGRAM_UPGRADE_BASE") != BASE:
        pytest.skip("The exact pre-migration source revision was not opted into")
    target = tmp_path / "old"
    target.mkdir()
    archive = tmp_path / "old.tar"
    try:
        subprocess.run(["git", "archive", "-o", str(archive), BASE], cwd=ROOT, check=True,
                       capture_output=True, timeout=15)
        # The exact preceding local Git tree is trusted; no external input.
        subprocess.run(["tar", "-xf", str(archive), "-C", str(target)], check=True,
                       capture_output=True, timeout=15)
    finally:
        archive.unlink(missing_ok=True)
    return target


@contextmanager
def _pg_fixture(tmp_path):
    names = ("postgres", "initdb", "pg_ctl", "pg_dump", "pg_restore")
    if not (binary_dir := os.environ.get("MNERYS_M7_PG_BIN_DIR")):
        pytest.skip("Native PostgreSQL 17 binaries not supplied")
    if not all((Path(binary_dir) / name).is_file() for name in names):
        pytest.fail("Incomplete native PostgreSQL 17 fixture binaries")
    import psycopg2

    runtime = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
    version = subprocess.check_output([str(Path(binary_dir) / "postgres"), "--version"], env=runtime)
    assert b"(PostgreSQL) 17." in version
    admin_password = secrets.token_hex(24)
    password_file = tmp_path / "admin"
    password_file.touch(mode=0o600)
    password_file.write_text(admin_password + "\n")
    datadir, log = tmp_path / "pg", tmp_path / "pg.log"

    def pg_tool(tool, *args):
        run = subprocess.run([str(Path(binary_dir) / tool), *args], env=runtime, capture_output=True, timeout=25)
        _expect(run, 0, tool)

    pg_tool("initdb", "-D", str(datadir), "--username=fixture_admin", "--auth=scram-sha-256",
            f"--pwfile={password_file}")
    password_file.unlink()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    try:
        pg_tool("pg_ctl", "-D", str(datadir), "-l", str(log),
                "-o", f"-h 127.0.0.1 -p {port} -k ''", "-w", "start")
        role_password = secrets.token_hex(24)
        admin = psycopg2.connect(host="127.0.0.1", port=port, user="fixture_admin", dbname="postgres",
                                 password=admin_password, connect_timeout=5)
        try:
            admin.autocommit = True
            with admin.cursor() as conn:
                conn.execute("CREATE ROLE tg_upgrade LOGIN PASSWORD %s", (role_password,))
                conn.execute("CREATE DATABASE native_upgrade OWNER tg_upgrade")
                conn.execute("CREATE DATABASE native_rollback OWNER tg_upgrade")
        finally:
            admin.close()
        yield tuple(URL.create("postgresql+psycopg2", username="tg_upgrade", password=role_password,
                               host="127.0.0.1", port=port, database=db) for db in (
                                   "native_upgrade", "native_rollback"
                               ))
    finally:
        if (datadir / "postmaster.pid").exists():
            pg_tool("pg_ctl", "-D", str(datadir), "-m", "fast", "-w", "stop")


@contextmanager
def _dbs(tmp_path, backend, source, restored):
    if backend == "postgres":
        with _pg_fixture(tmp_path) as pg:
            yield pg
    else:
        yield tuple(URL.create("sqlite", database=str(data / "app.db")) for data in (source, restored))


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_native_app_boots_after_telegram_upgrade_and_rolls_back_from_verified_backup(
    tmp_path, old_source, backend, monkeypatch,
):
    # This drill always provisions its own database rather than invoking a CI container.
    monkeypatch.delenv("MNERYS_M7_PG_CI_CONTAINER", raising=False)
    source = tmp_path / "data"
    restored = tmp_path / "restored"
    source.mkdir(mode=0o700)
    marker = tmp_path / "archive.tgz"
    password = new_fixture_password()
    with _dbs(tmp_path, backend, source, restored) as (db, rollback):
        live_env = _child_env(tmp_path, source, db.render_as_string(hide_password=False))
        old = live_env | {"PYTHONPATH": str(old_source), "FIXTURE_PASSWORD": password}
        current = live_env | {"FIXTURE_PASSWORD": password}
        _expect(_run(["-c", NATIVE, "seed"], old, tmp_path), 0, "Pre-upgrade application")

        # The old app process has exited before either capture. Use the project's
        # file archive and verified restore; PG uses its separate native archive.
        backup = ROOT / "scripts/odysseus-backup"
        _expect(_run([str(backup), "snapshot", "--out", str(marker)], {"PATH": old["PATH"],
                     "ODYSSEUS_DATA_DIR": str(source)}, tmp_path), 0, "Stopped-writer file backup")
        _expect(_run([str(backup), "verify", str(marker)], {"PATH": old["PATH"],
                     "ODYSSEUS_DATA_DIR": str(source)}, tmp_path), 0, "Archive verification")
        if backend == "postgres":
            archive = _native_cli("pg_dump", db, "--format=custom", "--no-owner", "--no-privileges")
            assert archive.startswith(b"PGDMP")
            unprepared = _run(["-c", NATIVE, "upgraded"], current, tmp_path)
            _expect(unprepared, 1, "Candidate must refuse unmigrated PostgreSQL")
            assert b"telegram_reply_targets.inbound_message_id" in unprepared.stderr

        _expect(_run([str(MIGRATION), "--check"], current, tmp_path), 3, "Unmigrated schema check")
        approved = current | {"MNERYS_TELEGRAM_TURN_STATUS_MIGRATION_APPROVED": "1"}
        _expect(_run([str(MIGRATION), "--apply", "--verified-backup"], approved, tmp_path), 0, "Explicit migration")
        _expect(_run([str(MIGRATION), "--check"], current, tmp_path), 0, "Migrated schema check")
        _expect(_run(["-c", NATIVE, "upgraded"], current, tmp_path), 0, "Migrated native app")

        if backend == "postgres":
            _native_cli("pg_restore", rollback, "--single-transaction", "--no-owner", "--no-privileges",
                        input_data=archive)
        _expect(_run([str(backup), "restore", str(marker), "--yes", "--writer-stopped"],
                     {"PATH": old["PATH"], "ODYSSEUS_DATA_DIR": str(restored)}, tmp_path), 0,
                "Stopped-writer file restore")
        rolled = old | {"ODYSSEUS_DATA_DIR": str(restored), "DATABASE_URL": rollback.render_as_string(
            hide_password=False
        )}
        _expect(_run(["-c", NATIVE, "rolled-back"], rolled, tmp_path), 0, "Original app on restored copy")
        _expect(_run([str(MIGRATION), "--check"], current, tmp_path), 0, "Source retains migrated schema")
