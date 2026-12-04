"""The first Web workspace bind is a durable setting seen by the installed CLI."""

import json

import pytest
from sqlalchemy.orm import sessionmaker

from core import database
from src.gateway_session_store import SessionStoreError, update_owner_session

from tests.helpers.accounts import new_fixture_password
from tests.smoke.stub_provider import MODEL_PRIMARY, REPLY_MARKER, StubProvider
from tests.test_mcp_native_live import _native_app
from tests.test_mnerys_cli_live_gateway import live_env
from tests.test_mnerys_gateway_text_sqlite_integration import isolated_legacy_session_database


def test_initial_web_workspace_bind_updates_cli_revision_only_once(live_env, tmp_path):
    account = {"username": "workspace-fixture", "password": new_fixture_password()}
    working = tmp_path / "gardening"
    working.mkdir()
    temporary = tmp_path / "seasonal"
    temporary.mkdir()
    with StubProvider() as provider, _native_app(live_env["entry"], tmp_path) as (web, cli, endpoint):
        assert web.post("/api/auth/setup", json=account).status_code == 200
        assert web.post("/api/auth/login", json=account).status_code == 200
        issued = web.post("/api/tokens", data={"name": "Workspace fixture", "profile": "chat"})
        assert issued.status_code == 200 and issued.json()["scopes"] == ["chat"]
        cli("connect", "--endpoint", endpoint, "--token-stdin", "--verify", secret=issued.json()["token"])
        route = web.post("/api/model-endpoints", data={
            "name": "Synthetic workspace fixture", "base_url": provider.base_url,
            "endpoint_kind": "local", "skip_probe": "true", "container_local": "true",
            "shared": "false", "pinned_models": json.dumps([MODEL_PRIMARY]),
        })
        assert route.status_code == 200
        created = web.post("/api/v1/sessions", json={
            "name": "Gardening notes", "endpoint_id": route.json()["id"], "model": MODEL_PRIMARY,
        })
        assert created.status_code == 201
        sid = created.json()["id"]
        cleared = json.loads(cli("sessions", "edit", sid, "--clear-cwd", "--json"))
        assert cleared["cwd"] is None

        def settings():
            return json.loads(cli("sessions", "settings", sid, "--json"))

        def send(workspace, text):
            response = web.post("/api/chat_stream", data={
                "session": sid, "message": text, "mode": "chat", "workspace": str(workspace),
            })
            assert response.status_code == 200 and REPLY_MARKER in response.text
            assert text in provider.recorder.prompts()

        before = settings()
        assert before["cwd"] is None
        send(working, "Say hello to the garden.")
        first = settings()
        assert first["cwd"] == str(working)
        send(temporary, "Say hello to the lavender.")
        second = settings()
        assert second["cwd"] == str(working)
        # Both ordinary turns also commit history; compare with the turn that
        # only uses a request-scoped override and cannot update the setting.
        assert first["revision"] - before["revision"] == 1 + second["revision"] - first["revision"]
        committed = json.loads(cli(
            "sessions", "edit", sid, "--cwd", str(temporary),
            "--expected-revision", str(second["revision"]), "--json",
        ))
        readback = web.get(f"/api/v1/sessions/{sid}/settings")
        assert readback.status_code == 200
        assert readback.json()["cwd"] == committed["cwd"] == str(temporary)
        assert readback.json()["revision"] == committed["revision"] == second["revision"] + 1


@pytest.mark.parametrize("followup", ("changed", "archived", "already-bound"))
def test_initial_bind_does_not_overwrite_newer_session_state(
    isolated_legacy_session_database, monkeypatch, tmp_path, followup,
):
    session, manager, engine, *_ = isolated_legacy_session_database
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", factory)
    requested = tmp_path / "garden"
    requested.mkdir()
    elsewhere = tmp_path / "seasonal"
    elsewhere.mkdir()
    session.incarnation_id = "fixture-incarnation"
    session.revision = 3
    with factory.begin() as db:
        row = db.get(database.Session, session.id)
        row.incarnation_id = session.incarnation_id
        row.revision = 4 if followup == "changed" else 3
        row.cwd = str(elsewhere) if followup == "already-bound" else None
        row.archived = followup == "archived"

    with pytest.raises(SessionStoreError) as rejected:
        update_owner_session(
            manager, session, "alice", cwd=str(requested), require_unbound_cwd=True,
        )
    assert rejected.value.status_code == 409
    with factory() as db:
        row = db.get(database.Session, session.id)
        assert row.cwd == (str(elsewhere) if followup == "already-bound" else None)
        assert row.revision == (4 if followup == "changed" else 3)
    assert session.cwd is None and session.revision == 3
