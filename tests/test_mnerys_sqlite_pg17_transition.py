"""Rehearse the documented SQLite-to-PostgreSQL switch with a real app."""

from contextlib import closing
from hashlib import sha256
import json
import os
import sqlite3
import subprocess
import sys
import textwrap

import pytest
from sqlalchemy import create_engine, text

from tests.helpers.accounts import new_fixture_password
from tests.test_mnerys_pg17_native_recovery import _child_env, _run_child
from tests.test_mnerys_pg17_restore_drill import _isolated_url, _verify_target


_SCENARIO = textwrap.dedent("""
    from contextlib import closing
    import os
    from pathlib import Path
    import socket
    import sys

    def no_provider_network(*_args, **_kwargs):
        raise OSError("Only the dedicated SQL driver connection is allowed")

    socket.socket.connect = no_provider_network
    socket.socket.connect_ex = no_provider_network
    socket.create_connection = no_provider_network

    from fastapi.testclient import TestClient
    from sqlalchemy import text
    from app import app
    from core.database import ChatMessage, ModelEndpoint, Session, SessionLocal, engine

    phase, database, token_file = sys.argv[1:]
    token_file = Path(token_file)
    if database == "sqlite":
        assert engine.dialect.name == "sqlite"
    else:
        assert engine.dialect.name == "postgresql"
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT current_database()")) == database

    owner = {"username": "fixture-cutover-owner", "password": os.environ["MNERYS_TEST_ACCOUNT_PASSWORD"]}
    web = {"Origin": "http://fixture", "Sec-Fetch-Site": "same-origin"}
    session_id = "native-cutover-fixture"
    settings = f"/api/v1/sessions/{session_id}/settings"
    history = f"/api/v1/sessions/{session_id}"
    checklist = "/api/v1/onboarding"

    with TestClient(app, base_url="http://fixture") as browser:
        if phase == "seed":
            assert browser.post("/api/auth/setup", headers=web, json=owner).status_code == 200
        assert browser.post("/api/auth/login", headers=web, json=owner).status_code == 200
        if phase == "seed":
            with SessionLocal.begin() as db:
                db.add(ModelEndpoint(id="inert-source-route", name="Inert source route",
                                     base_url="http://127.0.0.1:9/v1", api_key="synthetic-route-value",
                                     pinned_models='["fixture-model"]', owner=owner["username"]))
                db.add(Session(
                    id=session_id, owner=owner["username"], incarnation_id="cutover-fixture-epoch",
                    name="Before the backend switch", revision=3, model="fixture-model",
                    endpoint_url="http://127.0.0.1:9/v1", endpoint_id="inert-source-route",
                ))
                db.flush()
                db.add(ChatMessage(id="fixture-message", session_id=session_id,
                                   role="assistant", content="Only a synthetic saved reply."))
            assert browser.patch(checklist, headers=web, json={"action": "resume", "revision": 0}).status_code == 200
            issued = browser.post("/api/tokens", headers=web, data={"name": "fixture-token", "profile": "chat"})
            assert issued.status_code == 200 and issued.json()["scopes"] == ["chat"]
            with os.fdopen(os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
                out.write(issued.json()["token"])

        with SessionLocal() as db:
            assert db.get(ModelEndpoint, "inert-source-route").api_key == "synthetic-route-value"
        with closing(TestClient(app, base_url="http://fixture")) as terminal:
            auth = {"Authorization": "Bearer " + token_file.read_text()}
            def exact_views(path):
                one = browser.get(path)
                two = terminal.get(path, headers=auth)
                assert one.status_code == two.status_code == 200
                assert one.json() == two.json()
                return one.json()

            original = exact_views(settings)
            assert original["name"] == "Before the backend switch" and original["revision"] == 3
            messages = exact_views(history)["history"]
            assert len(messages) == 1 and messages[0]["content"] == "Only a synthetic saved reply."
            progress = exact_views(checklist)
            assert progress["status"] == "in_progress" and progress["revision"] == 1

            if phase == "mutate-postgres":
                stale = terminal.patch(settings.removesuffix("/settings"), headers=auth,
                                       json={"name": "Stale write", "expected_revision": 2})
                assert stale.status_code == 409 and exact_views(settings) == original
                applied = browser.patch(f"/api/v1/sessions/{session_id}", headers=web,
                                        json={"name": "Changed only on PostgreSQL", "expected_revision": 3})
                assert applied.status_code == 200
                assert exact_views(settings) == {**original, "name": "Changed only on PostgreSQL", "revision": 4}
                assert exact_views(history)["history"] == messages
""")


def test_native_sqlite_to_postgresql_preserves_session_auth_and_progress(tmp_path):
    dsn = os.getenv("MNERYS_M7_PG_MIGRATION_URL")
    if not dsn:
        pytest.skip("Dedicated native SQLite-to-PostgreSQL 17 fixture not supplied")
    target = _isolated_url(dsn, role="mnerys_m7_migration", database="mnerys_m7_migration")
    def verify_empty_target():
        pg = create_engine(target, hide_parameters=True)
        try:
            _verify_target(pg, target)
        finally:
            pg.dispose()

    verify_empty_target()

    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    source = data / "app.db"
    token = tmp_path / "temporary-test-token"
    original_env = _child_env(tmp_path, data, f"sqlite:///{source}")
    target_env = _child_env(tmp_path, data, dsn)

    fixture_auth = {"MNERYS_TEST_ACCOUNT_PASSWORD": new_fixture_password()}

    def boot(phase, database, env):
        # Child output can contain fixture authentication traces, so report only status.
        _run_child(["-c", _SCENARIO, phase, database, str(token)], env | fixture_auth, tmp_path, label=phase)

    def migrate(*options):
        run = subprocess.run(
            [sys.executable, "-m", "scripts.migrate_sqlite_to_postgres", "--sqlite", str(source), *options],
            env={**original_env, "MNERYS_MIGRATION_DATABASE_URL": dsn},
            cwd=tmp_path, capture_output=True, text=True, timeout=40,
        )
        # Expected failure messages from the command omit input DSNs and row data.
        if run.returncode:
            message = next((line for line in run.stderr.splitlines() if line.startswith("MIGRATION BLOCKED: ")), "")
            pytest.fail(f"Isolated migration failed (exit {run.returncode}). {message}")
        return json.loads(run.stdout)

    try:
        boot("seed", "sqlite", original_env)
        # Source process has exited. Do not run two writers around the switch.
        original_db = sha256(source.read_bytes()).digest()
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as conn:
            raw = conn.execute("SELECT api_key FROM model_endpoints WHERE id='inert-source-route'").fetchone()[0]
            assert raw.startswith("enc:") and "synthetic-route-value" not in raw
            encrypted_digest = sha256(raw.encode()).digest()
        plan = migrate("--check")
        assert plan["result"] == "validated" and plan["target_unchanged"] is True
        assert plan["rows"] >= 2
        verify_empty_target()
        assert sha256(source.read_bytes()).digest() == original_db, "preflight changed the SQLite source"
        copied = migrate("--apply", "--writer-stopped")
        assert copied["result"] == "migrated" and copied["rows_verified"] == plan["rows"]
        assert copied["application_configuration_unchanged"] is True
        assert sha256(source.read_bytes()).digest() == original_db, "copy changed the SQLite source"
        target_engine = create_engine(target, hide_parameters=True)
        try:
            with target_engine.connect() as conn:
                raw = conn.execute(text(
                    "SELECT api_key FROM model_endpoints WHERE id='inert-source-route'"
                )).scalar_one()
                assert sha256(raw.encode()).digest() == encrypted_digest
        finally:
            target_engine.dispose()

        boot("mutate-postgres", target.database, target_env)
        assert sha256(source.read_bytes()).digest() == original_db, "PostgreSQL app changed the SQLite source"
        # Rehearse reading the original database only after the target stopped.
        # This is not a promise that reverting the connection migrates new data back.
        boot("read-original", "sqlite", original_env)
    finally:
        token.unlink(missing_ok=True)
