"""Fresh account and restart across the real Mnerys app, without any network I/O."""

import os
from pathlib import Path
import subprocess
import sys
import textwrap

ROOT = Path(__file__).resolve().parents[1]

_SCENARIO = textwrap.dedent("""
    import os
    import socket
    import sys
    import time
    from datetime import datetime, timedelta, timezone

    from fastapi.testclient import TestClient

    def refuse_network(*_args, **_kwargs):
        raise OSError("Network disabled for the isolated app fixture")

    socket.socket.connect = refuse_network
    socket.socket.connect_ex = refuse_network
    socket.create_connection = refuse_network

    from app import app
    from core.database import ChatMessage, GatewayTurn, ModelEndpoint, Session, SessionLocal

    phase = sys.argv[1]
    http = TestClient(app, base_url="http://local-test")
    if phase == "restart":
        http.__enter__()
        assert app.state.gateway_reminders_scheduling is True
    creds = {"username": "setup-fixture", "password": "Fixture-Password-29!"}
    export_name = 'Garden & "Kitchen"'
    headers = {"Origin": "http://local-test", "Sec-Fetch-Site": "same-origin"}
    checklist, reminders = "/api/v1/onboarding", "/api/v1/workflows/reminders"
    assert http.get(checklist, follow_redirects=False).status_code in (302, 303, 307, 401, 403)

    if phase == "fresh":
        created = http.post("/api/auth/setup", headers=headers, json=creds)
        assert created.status_code == 200, created.status_code
    logged_in = http.post("/api/auth/login", headers=headers, json=creds)
    assert logged_in.status_code == 200 and logged_in.json()["ok"] is True

    loaded = http.get(checklist)
    assert loaded.status_code == 200, loaded.status_code
    if phase == "restart":
        with SessionLocal() as db:
            shared_web_id = db.query(GatewayTurn.id).filter(
                GatewayTurn.owner == creds["username"],
                GatewayTurn.policy_version == "web-strict-text-v1",
            ).scalar()
        assert shared_web_id
        assert http.get(f"/api/v1/turns/{shared_web_id}/saved-view").json() == {
            "turn_id": shared_web_id, "status": "completed", "text": "Four, from the local Web fixture.",
        }
    if phase == "fresh":
        assert loaded.json()["status"] == "not_started"
        with SessionLocal.begin() as db:
            db.add(Session(id="settings-fixture", owner=creds["username"], name="Original settings",
                           endpoint_url="http://127.0.0.1:9/v1", model="fixture",
                           incarnation_id="settings-epoch", revision=0))
        shared = "/api/v1/sessions/settings-fixture"
        web = "/api/session/settings-fixture"
        invalid_edit = http.patch(web, headers=headers,
                                  data={"name": "must not stick", "reasoning_effort": "invalid"})
        assert invalid_edit.status_code == 400, invalid_edit.status_code
        assert http.get(shared + "/settings").json()["name"] == "Original settings"
        settings = http.patch(web, headers=headers, data={"name": "From browser", "expected_revision": "0"})
        assert settings.status_code == 200, settings.status_code
        assert settings.json()["revision"] == 1
        assert http.get(shared + "/settings").json()["name"] == "From browser"
        stale = http.patch(web, headers=headers, data={"name": "Stale rename", "expected_revision": "0"})
        assert stale.status_code == 409
        assert http.get(shared + "/settings").json()["revision"] == 1
        with SessionLocal.begin() as db:
            db.add(ModelEndpoint(id="settings-registry", owner=creds["username"], name="Pinned test",
                                 base_url="https://pinned.invalid/v1", endpoint_kind="api",
                                 cached_models='["vendor/cached"]', pinned_models='["vendor/pinned","vendor/second"]',
                                 is_enabled=True))
        current_models = http.get("/api/v1/models")
        assert current_models.status_code == 200, current_models.status_code
        assert current_models.json()["models"] == [
            {"id": "vendor/pinned", "host": "pinned.invalid", "endpoint_id": "settings-registry"},
            {"id": "vendor/second", "host": "pinned.invalid", "endpoint_id": "settings-registry"},
        ]
        route = {"model": "vendor/pinned", "endpoint_id": "settings-registry",
                 "endpoint_url": "https://ignored.invalid/v1", "expected_revision": "1"}
        hidden_pick = http.patch(web, headers=headers, data={
            **route, "model": "vendor/cached", "name": "must not stick",
        })
        assert hidden_pick.status_code == 400, hidden_pick.status_code
        assert http.get(shared + "/settings").json()["name"] == "From browser"
        saved_pick = http.patch(web, headers=headers, data=route)
        assert saved_pick.status_code == 200, saved_pick.status_code
        assert saved_pick.json()["endpoint_url"] == "https://pinned.invalid/v1/chat/completions"
        assert saved_pick.json()["revision"] == 2
        stale_pick = http.patch(web, headers=headers, data=route)
        assert stale_pick.status_code == 409, stale_pick.status_code
        stale_gateway = http.patch(shared, headers=headers, json={
            "name": "must not stick through Gateway either", "expected_revision": 1,
        })
        assert stale_gateway.status_code == 409, stale_gateway.status_code
        gateway_settings = http.get(shared + "/settings").json()
        assert (gateway_settings["model"], gateway_settings["endpoint_id"]) == ("vendor/pinned", "settings-registry")
        hidden_gateway = http.patch(shared, headers=headers, json={
            "model": "vendor/cached", "name": "not selectable", "expected_revision": 2,
        })
        assert hidden_gateway.status_code == 400, hidden_gateway.status_code
        selected_gateway = http.patch(shared, headers=headers, json={
            "model": "vendor/second", "expected_revision": 2,
        })
        assert selected_gateway.status_code == 200, selected_gateway.text
        assert selected_gateway.json()["endpoint_id"] == "settings-registry"
        assert selected_gateway.json()["revision"] == 3
        with SessionLocal.begin() as db:
            db.add(Session(id="export-fixture", owner=creds["username"], name=export_name,
                           endpoint_url="http://127.0.0.1:9/v1", model="fixture",
                           incarnation_id="export-epoch", revision=0))
            db.flush()
            for ordinal, role, text, metadata in (
                (1, "user", "Visible prompt.", None),
                (2, "system", "Private system context.", None),
                (3, "assistant", "Hidden draft.", '{"hidden":true}'),
                (4, "assistant", "Saved reply <em>literal</em>.", '{"internal_fixture":"do not include"}'),
                (5, "user", '[{"type":"text","text":"Photo caption."},{"type":"image_url","image_url":{"url":"fixture-bytes"}}]', None),
                (6, "tool", "Hidden execution detail.", None),
                (7, "assistant", "Unmarked corrupt metadata.", '{"hidden":'),
            ):
                db.add(ChatMessage(id=f"export-fixture-{ordinal}", session_id="export-fixture",
                                   role=role, content=text, meta_data=metadata,
                                   timestamp=datetime(2080, 1, 1, 0, 0, ordinal)))
        cli_export = http.get("/api/v1/sessions/export-fixture/export")
        web_export = http.get("/api/session/export-fixture/export", params={"fmt":"json"})
        assert cli_export.status_code == web_export.status_code == 200
        assert cli_export.headers["Cache-Control"] == web_export.headers["Cache-Control"] == "private, no-store"
        expected = [
            {"role":"user","content":"Visible prompt."},
            {"role":"assistant","content":"Saved reply <em>literal</em>."},
            {"role":"user","content":"Photo caption."},
        ]
        assert cli_export.json()["name"] == web_export.json()["name"] == export_name
        assert cli_export.json()["messages"] == web_export.json()["messages"] == expected
        assert set(web_export.json()) == {"name", "model", "exported", "messages"}
        for kind in ("html", "txt", "md"):
            exported = http.get("/api/session/export-fixture/export", params={"fmt":kind})
            assert exported.status_code == 200 and "Visible prompt." in exported.text
            assert "Hidden draft." not in exported.text and "fixture-bytes" not in exported.text
            assert "attachment;" in exported.headers["Content-Disposition"]
            if kind == "html":
                escaped_name = "Garden &amp; &quot;Kitchen&quot;"
                assert f"<title>{escaped_name}</title>" in exported.text
                assert f"<h1>{escaped_name}</h1>" in exported.text
                assert export_name not in exported.text
                assert exported.headers["X-Content-Type-Options"] == "nosniff"
                assert "&lt;em&gt;literal&lt;/em&gt;" in exported.text
        records = app.state.gateway_turn_records
        for token, epoch in (("saved-turn", "settings-epoch"), ("retired-turn", "old-epoch")):
            records.open_turn(owner=creds["username"], session_id="settings-fixture",
                              incarnation_id=epoch, turn_id=token)
            records.append_event(turn_id=token, owner=creds["username"], sequence=1,
                                 kind="message.final", payload={"text": "<em>literal reply</em>"})
            records.finalize_turn(turn_id=token, owner=creds["username"], status="completed")
        saved_view = http.get("/turns/saved-turn")
        assert saved_view.status_code == 200, saved_view.text
        assert "&lt;em&gt;literal reply&lt;/em&gt;" in saved_view.text
        assert "mnerys turns watch saved-turn --live" in saved_view.text
        assert "<em>literal reply</em>" not in saved_view.text
        assert saved_view.headers["Cache-Control"] == "private, no-store"
        recent = http.get("/api/v1/sessions/settings-fixture/turns")
        assert recent.status_code == 200 and recent.headers["Cache-Control"] == "private, no-store"
        assert [item["turn_id"] for item in recent.json()["turns"]] == ["saved-turn"]
        web_recent = http.get("/turns/saved-turn/conversation")
        assert web_recent.status_code == 200 and web_recent.headers["Cache-Control"] == "private, no-store"
        assert "mnerys turns list --session settings-fixture" in web_recent.text
        assert 'href="/turns/saved-turn"' in web_recent.text
        assert 'href="/turns/retired-turn"' not in web_recent.text and "literal reply" not in web_recent.text
        assert http.get("/turns/retired-turn/conversation").status_code == 404
        assert http.get("/api/v1/sessions/settings-fixture/turns?limit=101").status_code == 422
        watched = http.get("/api/v1/turns/saved-turn/saved-view")
        assert watched.status_code == 200 and watched.headers["Cache-Control"] == "private, no-store"
        assert watched.json() == {"turn_id": "saved-turn", "status": "completed", "text": "<em>literal reply</em>"}
        assert http.get("/turns/retired-turn").status_code == 404
        assert http.get("/api/v1/turns/retired-turn/saved-view").status_code == 404
        assert http.get("/api/v1/turns/retired-turn/saved-view?after_text=0").status_code == 404
        assert http.get("/api/v1/turns/saved-turn/saved-view?after_text=-1").status_code == 422
        preview = http.get("/api/v1/turns/saved-turn/saved-view?after_text=0")
        assert preview.json() == {**watched.json(), "preview": "", "next_after_text": 0}
        from src import turn_service
        with SessionLocal.begin() as db:
            db.add(Session(id="web-origin-fixture", owner=creds["username"], name="Web origin fixture",
                           endpoint_url="https://pinned.invalid/v1/chat/completions", model="vendor/second",
                           endpoint_id="settings-registry", incarnation_id="web-origin-epoch", revision=0))
        os.environ["MNERYS_M21_WEB_TEXT_ROUTING"] = "1"
        calls = []
        async def local_model(*_args, **_kwargs):
            calls.append(True)
            yield 'data: {"delta":"Four, from the local Web fixture."}\\n\\n'
            yield 'data: [DONE]\\n\\n'
        turn_service.stream_agent_loop = local_model
        originated = http.post("/api/chat_stream", headers=headers, data={
            "session": "web-origin-fixture", "message": "What is two plus two?",
            "mode": "chat", "no_memory": "true", "use_rag": "false",
            "gateway_profile": "text_v1", "active_doc_state": "none",
        })
        assert originated.status_code == 200, (originated.status_code, originated.text)
        originated_id = originated.headers["x-odysseus-run-id"]
        assert originated.headers["x-mnerys-saved-turn"] == originated_id
        assert len(calls) == 1 and "Four, from the local Web fixture." in originated.text, originated.text
        issued = http.post("/api/tokens", headers=headers, data={"name": "Local strict parity", "profile": "chat"})
        assert issued.status_code == 200, (issued.status_code, issued.text)
        with TestClient(app, base_url="http://local-test") as remote:
            web_turn = remote.get(f"/api/v1/turns/{originated_id}/saved-view", headers={
                "Authorization": "Bearer " + issued.json()["token"],
            })
            assert web_turn.status_code == 200, (web_turn.status_code, web_turn.text)
            assert web_turn.json() == {
                "turn_id": originated_id, "status": "completed", "text": "Four, from the local Web fixture.",
            }
            for review_id, review_turn, epoch in (
                ("current-review", "saved-turn", "settings-epoch"),
                ("retired-review", "retired-turn", "old-epoch"),
            ):
                records.record_approval(
                    approval_id=review_id, owner=creds["username"], session_id="settings-fixture",
                    incarnation_id=epoch, turn_id=review_turn, tool_name="manage_notes",
                    operation_digest="native-private-digest", resource_identity=None, effective_authority=None,
                    expires_at=datetime.now(timezone.utc) + timedelta(minutes=2),
                )
            reviews = remote.get("/api/v1/sessions/settings-fixture/approvals", headers={
                "Authorization": "Bearer " + issued.json()["token"],
            })
            assert reviews.status_code == 200, (reviews.status_code, reviews.text)
            assert [row["approval_id"] for row in reviews.json()["approvals"]] == ["current-review"]
            view = http.get("/turns/saved-turn/approvals")
            assert view.status_code == 200 and "current-review" in view.text
            assert "retired-review" not in view.text and "native-private-digest" not in view.text
            assert 'href="/turns/saved-turn/approvals"' in http.get("/turns/saved-turn").text
            refused = remote.get("/turns/saved-turn/approvals", follow_redirects=False, headers={
                "Authorization": "Bearer " + issued.json()["token"],
            })
            assert refused.status_code in (302, 401, 403) and "current-review" not in refused.text
        assert len(calls) == 1
        os.environ["MNERYS_M21_WEB_CORE_CUTOVER"] = "1"
        # The ordinary Web composer sends agent mode and no strict profile.
        ordinary_web = http.post("/api/chat_stream", headers=headers, data={
            "session": "web-origin-fixture", "message": "What is two plus three?",
            "mode": "agent", "no_memory": "true", "use_rag": "false",
        })
        assert ordinary_web.status_code == 200, (ordinary_web.status_code, ordinary_web.text)
        normal_id = ordinary_web.headers["x-odysseus-run-id"]
        assert ordinary_web.headers["x-mnerys-saved-turn"] == normal_id
        assert normal_id != originated_id and len(calls) == 2
        observed = http.get(f"/api/v1/turns/{normal_id}/saved-view?after_text=0")
        assert observed.json() == {
            "turn_id": normal_id, "status": "completed", "text": "Four, from the local Web fixture.",
            "preview": "", "next_after_text": 0,
        }, (observed.status_code, observed.text)
        projected = list(records.iter_events(turn_id=normal_id, owner=creds["username"]))
        terminal = next(event for event in projected if event["kind"] == "turn.completed")
        response_id = terminal["payload"]["assistant_receipt"]
        replay = http.get(f"/api/v1/turns/{normal_id}/events")
        assert replay.status_code == 200 and '"kind":"turn.completed","payload":{}' in replay.text
        assert "assistant_receipt" not in replay.text
        with SessionLocal.begin() as db:
            normal_message = db.get(ChatMessage, response_id)
            assert normal_message.session_id == "web-origin-fixture"
            normal_message.content = "Edited committed reply."
        assert http.get(f"/api/v1/turns/{normal_id}/saved-view").json()["text"] == "Edited committed reply."
        with SessionLocal.begin() as db:
            db.delete(db.get(ChatMessage, response_id))
        assert http.get(f"/api/v1/turns/{normal_id}/saved-view").json()["text"] is None
        assert len(calls) == 2
        with TestClient(app, base_url="http://local-test") as signed_out:
            unauth = signed_out.get("/turns/saved-turn", follow_redirects=False)
            assert unauth.status_code in (302, 401) and "literal reply" not in unauth.text
        text_import = http.post("/api/v1/attachments/text?format=md",
                                headers={**headers, "Content-Type": "text/markdown"},
                                content=b"Fixture text. No outbound model called.")
        assert text_import.status_code == 201, text_import.status_code
        assert set(text_import.json()) == {"attachment_id"}
        assert app.state.chat_handler.upload_handler.resolve_upload(
            text_import.json()["attachment_id"], owner=creds["username"],
        )["name"] == "text-attachment.md"
        progress = http.patch(checklist, headers=headers, json={"action": "resume", "revision": 0})
        assert progress.status_code == 200, progress.status_code
        review = http.patch(checklist, headers=headers,
                            json={"action": "review", "revision": 1, "step": "identity"})
        assert review.status_code == 200 and review.json()["reviewed"] == ["identity"]
        invalid = http.patch(checklist, headers={"Origin": "https://elsewhere.invalid"},
                             json={"action": "skip", "revision": 2})
        assert invalid.status_code == 403
        due = datetime.now(timezone.utc) + timedelta(hours=2)
        receipt = http.post(reminders, headers=headers, json={
            "key": "fresh-native-private-reminder", "name": "Local fixture",
            "message": "Not sent outside this app", "scheduled_at": due.isoformat(),
        })
        assert receipt.status_code == 201, receipt.status_code
        assert receipt.json()["destination"] == "web"
        ready = http.post(reminders, headers=headers, json={
            "key": "due-native-private-reminder", "name": "Startup delivery fixture",
            "message": "This receipt must survive app startup.",
            "scheduled_at": (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat(),
        })
        assert ready.status_code == 201, ready.status_code
    else:
        assert loaded.json()["status"] == "in_progress"
        assert loaded.json()["reviewed"] == ["identity"]
        settings = http.get("/api/v1/sessions/settings-fixture/settings").json()
        assert (settings["name"], settings["revision"], settings["model"]) == ("From browser", 3, "vendor/second")
        saved_view = http.get("/turns/saved-turn")
        assert saved_view.status_code == 200 and "literal reply" in saved_view.text
        exported = http.get("/api/v1/sessions/export-fixture/export")
        assert exported.status_code == 200 and len(exported.json()["messages"]) == 3
        metadata_only = http.get("/api/v1/sessions/export-fixture/settings")
        assert metadata_only.status_code == 200 and metadata_only.json()["name"] == export_name
        read_after_restart = http.get("/api/v1/sessions/export-fixture")
        assert read_after_restart.status_code == 200
        assert "Unmarked corrupt metadata." not in read_after_restart.text
        for path in ("/api/history/export-fixture", "/api/history/export-fixture?limit=20"):
            display = http.get(path)
            assert display.status_code == 200 and "Visible prompt." in display.text
            assert "Unmarked corrupt metadata." not in display.text and "Hidden draft." not in display.text
        saved = http.get(reminders)
        assert saved.status_code == 200, saved.status_code
        records = saved.json()["reminders"]
        assert len(records) == 2
        pending = next(record for record in records if record["name"] == "Local fixture")

        if phase == "restart":
            assert pending["status"] == "active"
            assert app.state.gateway_reminders_scheduling
            for _ in range(160):
                result = http.get("/api/tasks/notification-logs")
                native = [row for row in result.json()["notifications"] if row["task_name"] == "Startup delivery fixture"]
                if native:
                    break
                time.sleep(0.1)
            assert len(native) == 1, "the real app scheduler did not publish the expected notice"
            assert native[0]["body"] == "This receipt must survive app startup."
            cancelled = http.post(reminders + "/" + pending["id"] + "/cancel", headers=headers)
            assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
        else:
            assert pending["status"] == "cancelled"
            no_runner = http.post(reminders, headers=headers, json={
                "key": "must-not-accept-without-runner", "name": "Not scheduled",
                "message": "Must fail closed",
                "scheduled_at": (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(),
            })
            assert no_runner.status_code == 503
        assert http.get(checklist).json()["reviewed"] == ["identity"]
        if phase == "restart":
            http.__exit__(None, None, None)
""")


def test_fresh_owner_workflows_and_checklist_survive_real_app_restart(tmp_path):
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(tmp_path),
        "AUTH_ENABLED": "true",
        "CHROMADB_CONNECT_TIMEOUT": "0.01",
        "CHROMADB_HOST": "127.0.0.1",
        "CHROMADB_PORT": "9",
        "DATABASE_URL": f"sqlite:///{tmp_path / 'app.db'}",
        "LOCALHOST_BYPASS": "false",
        "ODYSSEUS_DATA_DIR": str(tmp_path),
        "ODYSSEUS_DISABLE_MCP": "1",
        "OPENAI_API_KEY": "",
        "PYTHONPATH": str(ROOT),
        "PYTHON_DOTENV_DISABLED": "1",
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
    }
    for phase in ("fresh", "restart", "runner_disabled"):
        result = subprocess.run(
            [sys.executable, "-c", _SCENARIO, phase],
            env={**env, "ODYSSEUS_INPROCESS_TASKS": "0" if phase == "runner_disabled" else "1"},
            cwd=ROOT, text=True, capture_output=True, timeout=90,
        )
        assert result.returncode == 0, f"{phase}: {result.stderr[-3500:]}"
