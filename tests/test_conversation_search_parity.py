"""Native Web and installed CLI share the saved conversation search projection."""

from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess

from tests.test_mcp_native_live import _native_app
from tests.test_mnerys_cli_live_gateway import REPO, live_env


def test_installed_cli_search_agrees_with_the_signed_in_web_search(live_env, tmp_path):
    account = {"username": "search-fixture-owner", "password": "Search-Fixture-Only-19!"}
    with _native_app(live_env["entry"], tmp_path) as (web, cli, endpoint):
        assert web.post("/api/auth/setup", json=account).status_code == 200
        assert web.post("/api/auth/login", json=account).status_code == 200
        issued = web.post("/api/tokens", data={"name": "search fixture", "profile": "chat"})
        assert issued.status_code == 200 and issued.json()["scopes"] == ["chat"]
        cli("connect", "--endpoint", endpoint, "--token-stdin", "--verify", secret=issued.json()["token"])
        route = web.post("/api/model-endpoints", data={
            "name": "Unused fixture route", "base_url": "http://127.0.0.1:9/v1",
            "endpoint_kind": "local", "skip_probe": "true", "container_local": "true",
            "shared": "false", "pinned_models": '["fixture-model"]',
        })
        assert route.status_code == 200
        ids = {}
        for name in ("Fresh garden", "Archived garden"):
            created = web.post("/api/v1/sessions", json={
                "name": name, "endpoint_id": route.json()["id"], "model": "fixture-model",
            })
            assert created.status_code == 201
            ids[name] = created.json()["id"]
        sid = ids["Fresh garden"]
        archived = ids["Archived garden"]
        assert web.post(f"/api/session/{archived}/archive").status_code == 200

        # Seed ordinary transcript fixtures without any model or provider call.
        source = tmp_path / "native" / "app.db"
        with closing(sqlite3.connect(source, timeout=10)) as db:
            db.executemany(
                "INSERT INTO chat_messages (id, session_id, role, content, metadata, timestamp)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                [
                    ("visible-garden", sid, "user", "Water the 50% lavender in the garden & log it.", None, "2026-02-03 10:00:00"),
                    ("ordinary-answer", sid, "assistant", "Lavender is already watered.", "{}", "2026-02-02 10:00:00"),
                    ("ordinary-note", sid, "assistant", "Use the small terracotta pot.", None, "2026-02-01 10:00:00"),
                    ("archived-garden", archived, "user", "Lavender was in the previous garden.", None, "2026-02-04 10:00:00"),
                ],
            )
            db.commit()

        one = web.post("/api/search", json={"q": "50% lavender", "limit": 2})
        assert one.status_code == 200
        terminal = json.loads(cli("sessions", "search", "50% lavender", "--limit", "2", "--json"))
        assert terminal == one.json()
        legacy = web.get("/api/search", params={"q": "50% lavender", "limit": 100})
        assert legacy.status_code == 200 and legacy.json() == terminal["results"]
        assert one.headers["cache-control"] == "private, no-store"
        assert [item["message_id"] for item in terminal["results"]] == ["visible-garden"]
        assert terminal["partial"] is False
        for entry in terminal["results"]:
            assert entry["session_id"] == sid
            assert set(entry) == {"session_id", "session_name", "message_id", "role", "content_snippet", "timestamp"}
            assert "terracotta" not in json.dumps(entry)

        archived_web = web.post("/api/search", json={"q": "lavender", "archived": True})
        assert archived_web.status_code == 200 and archived_web.json()["archived"] is True
        archived_cli = json.loads(cli("sessions", "search", "lavender", "--archived", "--json"))
        assert archived_cli == archived_web.json()
        assert [hit["message_id"] for hit in archived_cli["results"]] == ["archived-garden"]
        assert [item["id"] for item in json.loads(cli("sessions", "archived", "--json"))["sessions"]] == [archived]

        limited = json.loads(cli("sessions", "search", "lavender", "--limit", "1", "--json"))
        assert [entry["message_id"] for entry in limited["results"]] == ["visible-garden"]
        assert limited["partial"] is True
        html = web.get("/api/search", params={"q": "missing plant"})
        assert html.status_code == 200 and html.json() == []

        node = shutil.which("node")
        if node and (REPO / "node_modules/playwright").is_dir():
            result = subprocess.run(
                [node, "--test", str(Path(__file__).with_name("conversationSearchBrowser.test.mjs"))],
                cwd=REPO, env={**os.environ, "MNERYS_SEARCH_TEST_ORIGIN": endpoint,
                               "MNERYS_SEARCH_TEST_ACCOUNT": json.dumps(account),
                               "MNERYS_SEARCH_TEST_SESSION": sid,
                               "MNERYS_SEARCH_TEST_ARCHIVE": archived},
                text=True, capture_output=True, timeout=45,
            )
            assert result.returncode == 0, result.stdout + result.stderr
            assert [item["id"] for item in json.loads(cli("sessions", "archived", "--json"))["sessions"]] == [archived]

        # Change scope in one client, then verify both clients see the same
        # persisted hit in exactly one scope without recreating the message.
        def search_in_both(archived_scope):
            response = web.post("/api/search", json={"q": "50% lavender", "archived": archived_scope})
            assert response.status_code == 200
            flags = ("--archived",) if archived_scope else ()
            installed = json.loads(cli("sessions", "search", "50% lavender", *flags, "--json"))
            assert installed == response.json()
            assert installed["partial"] is False
            return installed["results"]

        moved = json.loads(cli("sessions", "archive", sid, "--json"))
        assert moved["id"] == sid and moved["archived"] is True
        assert search_in_both(False) == []
        assert search_in_both(True) == terminal["results"]

        restored = web.post(f"/api/session/{sid}/unarchive")
        assert restored.status_code == 200 and restored.json()["status"] == "unarchived"
        assert search_in_both(True) == []
        assert search_in_both(False) == terminal["results"]
