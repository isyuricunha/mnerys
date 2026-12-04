"""Validate saved transcript and default presentation across native clients."""

from contextlib import closing
from datetime import datetime
import json
import secrets
import sqlite3

from tests.test_mcp_native_live import _native_app
from tests.test_mnerys_cli_live_gateway import live_env


def test_installed_cli_json_matches_authenticated_web_saved_export(live_env, tmp_path):
    account = {"username": "export-owner", "password": secrets.token_urlsafe(32)}
    with _native_app(live_env["entry"], tmp_path) as (web, cli, endpoint):
        assert web.post("/api/auth/setup", json=account).status_code == 200
        assert web.post("/api/auth/login", json=account).status_code == 200
        issued = web.post("/api/tokens", data={"name": "export fixture", "profile": "chat"})
        assert issued.status_code == 200
        cli("connect", "--endpoint", endpoint, "--token-stdin", "--verify", secret=issued.json()["token"])
        route = web.post("/api/model-endpoints", data={
            "name": "Unused fixture route", "base_url": "http://127.0.0.1:9/v1",
            "endpoint_kind": "local", "skip_probe": "true", "container_local": "true",
            "shared": "false", "pinned_models": '["fixture-model"]',
        })
        assert route.status_code == 200
        created = web.post("/api/v1/sessions", json={
            "name": "Test export", "endpoint_id": route.json()["id"], "model": "fixture-model",
        })
        assert created.status_code == 201
        sid = created.json()["id"]
        visible = "Água & lavanda"
        answer = "O vaso ficou perto da janela."
        answer_blocks = json.dumps([
            {"type": "text", "text": answer},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
        ])
        with closing(sqlite3.connect(tmp_path / "native" / "app.db", timeout=10)) as db:
            db.executemany(
                "INSERT INTO chat_messages (id, session_id, role, content, metadata, timestamp)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                [
                    ("answer", sid, "assistant", answer_blocks, None, "2026-02-03 10:01:00"),
                    ("question", sid, "user", visible, None, "2026-02-03 10:00:00"),
                    ("hidden", sid, "assistant", "hidden fixture marker", '{"hidden":true}', "2026-02-03 10:02:00"),
                    ("tool", sid, "tool", "tool fixture marker", None, "2026-02-03 10:03:00"),
                ],
            )
            db.commit()

        path = f"/api/session/{sid}/export"
        structured = web.get(path, params={"fmt": "json"})
        assert structured.status_code == 200
        assert structured.headers["content-type"].startswith("application/json")
        assert structured.headers["cache-control"] == "private, no-store"
        assert structured.headers["content-disposition"].endswith(".json")

        default_terminal = json.loads(cli("sessions", "export", sid))
        explicit_terminal = json.loads(cli("sessions", "export", sid, "--json"))
        expected = {
            "name": "Test export", "model": "fixture-model",
            "messages": [{"role": "user", "content": visible}, {"role": "assistant", "content": answer}],
        }
        for download in (structured.json(), default_terminal, explicit_terminal):
            assert datetime.fromisoformat(download.pop("exported")).utcoffset().total_seconds() == 0
            assert download == expected

        for params, media, extension, rendered in [
            ({}, "text/markdown", "md", f"### USER\n{visible}"),
            ({"fmt": "md"}, "text/markdown", "md", f"### USER\n{visible}"),
            ({"fmt": "txt"}, "text/plain", "txt", f"[USER]\n{visible}"),
            ({"fmt": "html"}, "text/html", "html", "Água &amp; lavanda"),
        ]:
            download = web.get(path, params=params)
            assert download.status_code == 200
            assert download.headers["content-type"].startswith(media)
            assert download.headers["content-disposition"].endswith(f".{extension}")
            assert rendered in download.text and answer in download.text
            assert all(marker not in download.text for marker in (
                "hidden fixture marker", "tool fixture marker", "base64,AA==",
            ))
