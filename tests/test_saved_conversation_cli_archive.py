"""The installed CLI and signed-in Web share reversible conversation archives."""

import json

import httpx
import pytest
from sqlalchemy.orm import sessionmaker

from core import database
from src.gateway_session_store import SessionStoreError, set_session_archived

from tests.helpers.accounts import new_fixture_password
from tests.test_mcp_native_live import _native_app
from tests.test_mnerys_cli_live_gateway import live_env
from tests.test_mnerys_gateway_text_sqlite_integration import isolated_legacy_session_database


def test_installed_cli_archive_and_restore_use_the_same_web_state(live_env, tmp_path):
    account = {"username": "fixture-terminal-archive", "password": new_fixture_password()}
    with _native_app(live_env["entry"], tmp_path) as (web, cli, endpoint):
        assert web.post("/api/auth/setup", json=account).status_code == 200
        assert web.post("/api/auth/login", json=account).status_code == 200
        issued = web.post("/api/tokens", data={"name": "CLI archive fixture", "profile": "chat"})
        assert issued.status_code == 200 and issued.json()["scopes"] == ["chat"]
        token = issued.json()["token"]
        cli("connect", "--endpoint", endpoint, "--token-stdin", "--verify", secret=token)
        registered = web.post("/api/model-endpoints", data={
            "name": "Inert archive fixture", "base_url": "http://127.0.0.1:9/v1",
            "endpoint_kind": "local", "container_local": "true", "skip_probe": "true",
            "shared": "false", "pinned_models": '["fixture-model"]',
        })
        assert registered.status_code == 200
        sessions = {}
        for title in ("Garden notes", "Recipe notes"):
            result = web.post("/api/v1/sessions", json={
                "name": title, "endpoint_id": registered.json()["id"], "model": "fixture-model",
            })
            assert result.status_code == 201
            sessions[title] = result.json()["id"]
        sid, other = (sessions[name] for name in ("Garden notes", "Recipe notes"))
        # Check the current bearer contract independently from the CLI parser.
        headers = {"Authorization": f"Bearer {token}"}
        with httpx.Client(base_url=endpoint, headers=headers, trust_env=False, timeout=5) as terminal:
            archived = terminal.post(f"/api/session/{other}/archive")
            assert archived.status_code == 200 and archived.json()["status"] == "archived"
            restored = terminal.post(f"/api/session/{other}/unarchive")
            assert restored.status_code == 200 and restored.json()["status"] == "unarchived"

        unrelated = {"username": "fixture-unrelated-reader", "password": new_fixture_password()}
        assert web.post("/api/auth/users", json=unrelated).status_code == 200
        with httpx.Client(
            base_url=endpoint, headers={"Origin": endpoint, "Sec-Fetch-Site": "same-origin"},
            trust_env=False, timeout=5,
        ) as reader:
            assert reader.post("/api/auth/login", json=unrelated).status_code == 200
            assert reader.post(f"/api/v1/sessions/{sid}/archive", json={"archived": True}).status_code == 404
            assert reader.get("/api/v1/sessions", params={"archived": "true"}).json()["sessions"] == []

        retained = "Water the lavender tomorrow."
        written = web.post(f"/api/session/{sid}/message", json={"role": "user", "content": retained})
        assert written.status_code == 200
        setting = json.loads(cli("sessions", "settings", sid, "--json"))
        archived = json.loads(cli(
            "sessions", "archive", sid, "--expected-revision", str(setting["revision"]), "--json",
        ))
        assert archived == {"id": sid, "archived": True, "revision": setting["revision"] + 1}
        assert json.loads(cli("sessions", "archive", sid, "--json")) == archived
        from_web = web.get("/api/sessions/archived")
        assert from_web.status_code == 200
        assert [row["id"] for row in from_web.json()["sessions"]] == [sid]
        assert [row["id"] for row in json.loads(cli("sessions", "list", "--json"))["sessions"]] == [other]
        assert [row["id"] for row in json.loads(cli("sessions", "archived", "--json"))["sessions"]] == [sid]
        archived_page = json.loads(cli("sessions", "show", sid, "--json"))
        assert archived_page["session"]["archived"] is True
        assert archived_page["history"] == [{"role": "user", "content": retained}]
        assert "[Archived, read-only]" in cli("sessions", "show", sid)
        with httpx.Client(base_url=endpoint, headers=headers, trust_env=False, timeout=5) as terminal:
            stale = terminal.post(f"/api/v1/sessions/{sid}/archive", json={
                "archived": False, "expected_revision": setting["revision"],
            })
            assert stale.status_code == 409
        assert [row["id"] for row in web.get("/api/sessions/archived").json()["sessions"]] == [sid]

        restored = json.loads(cli("sessions", "restore", sid, "--json"))
        assert restored == {"id": sid, "archived": False, "revision": archived["revision"] + 1}
        assert web.get("/api/sessions/archived").json()["sessions"] == []
        assert json.loads(cli("sessions", "archived", "--json"))["sessions"] == []
        restored_page = json.loads(cli("sessions", "show", sid, "--json"))
        assert restored_page["session"]["archived"] is False
        assert restored_page["history"] == archived_page["history"]
        assert "[Archived, read-only]" not in cli("sessions", "show", sid)
        history = web.get(f"/api/v1/sessions/{sid}").json()["history"]
        assert [(turn["role"], turn["content"]) for turn in history] == [("user", retained)]


def test_archive_writer_is_revision_checked_across_backends(
    isolated_legacy_session_database, monkeypatch,
):
    session, manager, engine, admission, *_ = isolated_legacy_session_database
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", factory)
    session.incarnation_id = "archive-fixture-incarnation"
    session.revision = 4
    with factory.begin() as db:
        row = db.get(database.Session, session.id)
        row.incarnation_id = session.incarnation_id
        row.revision = session.revision
        db.add(database.ChatMessage(
            id="archive-fixture-message", session_id=session.id, role="user", content="Garden notes",
        ))

    def apply(archived, expected_revision):
        return set_session_archived(
            manager, admission, archived=archived, expected_revision=expected_revision,
        )

    saved = apply(True, 4)
    assert saved == {"id": session.id, "archived": True, "revision": 5}
    assert apply(True, 5) == saved
    with pytest.raises(SessionStoreError) as stale:
        apply(False, 4)
    assert stale.value.status_code == 409
    with factory() as db:
        assert db.get(database.Session, session.id).archived is True
    assert apply(False, 5) == {"id": session.id, "archived": False, "revision": 6}
    with factory() as db:
        assert db.get(database.ChatMessage, "archive-fixture-message").content == "Garden notes"
