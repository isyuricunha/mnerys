"""Coordinated, stopped-writer PostgreSQL and data-directory recovery."""
import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest
from sqlalchemy import create_engine

from tests.helpers.accounts import new_fixture_password
from tests.test_mnerys_pg17_restore_drill import _isolated_url, _native_cli, _verify_target

ROOT = Path(__file__).resolve().parents[1]
_BACKUP = ROOT / "scripts/odysseus-backup"
_SCENARIO = textwrap.dedent("""
    import os
    from pathlib import Path
    import socket
    import sys

    def refuse_network(*_args, **_kwargs):
        raise OSError("Only the dedicated PostgreSQL driver connection is allowed")

    socket.socket.connect = refuse_network
    socket.socket.connect_ex = refuse_network
    socket.create_connection = refuse_network

    from fastapi.testclient import TestClient
    from sqlalchemy import text
    from app import app
    from core.database import ChatMessage, Session, SessionLocal, engine
    from tests.helpers.accounts import new_fixture_password

    phase, database_name, token_path = sys.argv[1:]
    token_path = Path(token_path)
    assert engine.dialect.name == "postgresql"
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT current_database()")) == database_name

    credentials = {"username": "native-recovery-fixture", "password": os.environ["MNERYS_TEST_ACCOUNT_PASSWORD"]}
    owner = credentials["username"]
    headers = {"Origin": "http://fixture", "Sec-Fetch-Site": "same-origin"}
    checklist = "/api/v1/onboarding"
    settings = "/api/v1/sessions/coordinated-conversation/settings"
    saved = "/api/v1/turns/coordinated-turn/saved-view"
    reply = {"turn_id": "coordinated-turn", "status": "completed", "text": "Restored Web answer."}
    retired = {"username": "synthetic-retired-account", "password": new_fixture_password()}

    with TestClient(app, base_url="http://fixture") as browser:
        assert browser.get(checklist, follow_redirects=False).status_code in (302, 303, 307, 401, 403)
        if phase == "seed":
            assert browser.post("/api/auth/setup", headers=headers, json=credentials).status_code == 200
        login = browser.post("/api/auth/login", headers=headers, json=credentials)
        assert login.status_code == 200 and login.json()["ok"]
        if phase == "seed":
            assert browser.post("/api/auth/users", headers=headers, json=retired).status_code == 200
            assert browser.request("DELETE", "/api/auth/users", headers=headers,
                                   json={"username": retired["username"]}).status_code == 200
            assert browser.patch(checklist, headers=headers, json={"action": "resume", "revision": 0}).status_code == 200
            assert browser.patch(checklist, headers=headers, json={
                "action": "review", "step": "identity", "revision": 1,
            }).status_code == 200
            with SessionLocal.begin() as db:
                db.add(Session(id="coordinated-conversation", owner=owner, incarnation_id="coordinated-epoch",
                               name="Original title", revision=0, model="fixture",
                               endpoint_url="http://127.0.0.1:9/v1"))
                db.flush()
                db.add(ChatMessage(id="coordinated-answer", session_id="coordinated-conversation",
                                   role="assistant", content=reply["text"]))
            records = app.state.gateway_turn_records
            records.open_turn(turn_id=reply["turn_id"], owner=owner, session_id="coordinated-conversation",
                              incarnation_id="coordinated-epoch", policy_version="web-recovery-v1")
            assert records.finalize_with_event(
                turn_id=reply["turn_id"], owner=owner, status="completed", kind="turn.completed",
                payload={"assistant_receipt": "coordinated-answer"},
            )
            issued = browser.post("/api/tokens", headers=headers, data={"name": "Synthetic restore", "profile": "chat"})
            assert issued.status_code == 200
            with os.fdopen(os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as token_file:
                token_file.write(issued.json()["token"])

        assert browser.post("/api/auth/users", headers=headers, json=retired).status_code == 409
        progress = browser.get(checklist).json()
        assert progress["revision"] == 2 and progress["reviewed"] == ["identity"]
        assert browser.get(settings).json()["name"] == "Original title"
        assert browser.get(saved).json() == reply
        web = browser.get("/turns/coordinated-turn")
        assert web.status_code == 200 and reply["text"] in web.text
        delegated = TestClient(app, base_url="http://fixture")
        auth = {"Authorization": "Bearer " + token_path.read_text()}
        assert delegated.get(saved, headers=auth).json() == reply
        assert delegated.get(checklist, headers=auth).json()["reviewed"] == ["identity"]
        if phase == "mutate-restored":
            updated = browser.patch("/api/session/coordinated-conversation", headers=headers,
                                    data={"name": "Restored copy title", "expected_revision": "0"})
            assert updated.status_code == 200 and updated.json()["revision"] == 1
            assert browser.get(settings).json()["name"] == "Restored copy title"
            updated = browser.patch(checklist, headers=headers, json={
                "action": "review", "step": "language", "revision": 2,
            })
            assert updated.status_code == 200 and updated.json()["reviewed"] == ["identity", "language"]
""")


def _child_env(home, data, database_url):
    return {
        "PATH": os.environ.get("PATH", os.defpath), "HOME": str(home),
        "AUTH_ENABLED": "true", "LOCALHOST_BYPASS": "false",
        "ODYSSEUS_DATA_DIR": str(data), "DATABASE_URL": database_url,
        "ODYSSEUS_DISABLE_MCP": "1", "ODYSSEUS_INPROCESS_TASKS": "0",
        "PYTHON_DOTENV_DISABLED": "1", "PYTHONPATH": str(ROOT),
        "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
        "CHROMADB_CONNECT_TIMEOUT": "0.01", "CHROMADB_HOST": "127.0.0.1",
        "CHROMADB_PORT": "9",
    }


def _run_child(args, env, workdir, *, label, diagnostic=False):
    result = subprocess.run(
        [sys.executable, *args], cwd=workdir, env=env, capture_output=True, text=True, timeout=75,
    )
    # The backup tool does not need connection credentials; scenario logs can
    # contain runtime configuration and never belong in the test output.
    detail = result.stderr[-1500:] if diagnostic else ""
    assert result.returncode == 0, f"{label} failed (exit {result.returncode}) {detail}"


def test_pg17_native_app_recovers_auth_checklist_and_saved_turn_from_two_stores(tmp_path):
    source_dsn, target_dsn = (os.getenv(f"MNERYS_M7_PG_APP_{name}_URL") for name in ("SOURCE", "TARGET"))
    if not source_dsn and not target_dsn:
        pytest.skip("Dedicated native PostgreSQL 17 app-recovery fixture not supplied")
    if not source_dsn or not target_dsn:
        pytest.fail("The native app recovery drill needs both isolated fixture URLs")
    source = _isolated_url(source_dsn, role="mnerys_m7_app_src", database="mnerys_m7_app_src")
    target = _isolated_url(target_dsn, role="mnerys_m7_app_dst", database="mnerys_m7_app_dst")
    assert source.port == target.port
    # Verify loopback, database name, nonprivileged role, version and emptiness
    # before starting any process that can write a database.
    for url in (source, target):
        engine = create_engine(url, hide_parameters=True)
        try:
            _verify_target(engine, url)
        finally:
            engine.dispose()

    source_data, target_data = tmp_path / "source", tmp_path / "restored"
    source_data.mkdir(mode=0o700)
    token_path = tmp_path / "synthetic-token"
    file_archive = tmp_path / "local-data.tgz"
    source_env, target_env = (_child_env(tmp_path, data, dsn) for data, dsn in (
        (source_data, source_dsn), (target_data, target_dsn),
    ))
    fixture_auth = {"MNERYS_TEST_ACCOUNT_PASSWORD": new_fixture_password()}
    try:
        _run_child(["-c", _SCENARIO, "seed", source.database, str(token_path)], source_env | fixture_auth,
                   tmp_path, label="Source app")
        # The source application exited before either capture. pg_dump's
        # consistent snapshot alone cannot synchronize with local files.
        for env, action in (
            (source_env, ["snapshot", "--out", str(file_archive)]),
            (source_env, ["verify", str(file_archive)]),
        ):
            _run_child([str(_BACKUP), *action], {k: v for k, v in env.items() if k != "DATABASE_URL"},
                       tmp_path, label=f"Data-directory {action[0]}", diagnostic=True)
        database_archive = _native_cli("pg_dump", source, "--format=custom", "--no-owner", "--no-privileges")
        assert database_archive.startswith(b"PGDMP")
        _native_cli("pg_restore", target, "--single-transaction", "--no-owner", "--no-privileges",
                    input_data=database_archive)
        assert not target_data.exists()
        _run_child([str(_BACKUP), "restore", str(file_archive), "--yes", "--writer-stopped"],
                   {k: v for k, v in target_env.items() if k != "DATABASE_URL"}, tmp_path,
                   label="Data-directory restore", diagnostic=True)
        _run_child(["-c", _SCENARIO, "mutate-restored", target.database, str(token_path)], target_env | fixture_auth,
                   tmp_path, label="Restored app")
        _run_child(["-c", _SCENARIO, "read-source", source.database, str(token_path)], source_env | fixture_auth,
                   tmp_path, label="Original app")
    finally:
        token_path.unlink(missing_ok=True)
