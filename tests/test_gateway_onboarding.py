"""Private checklist acceptance over the real Gateway route and preference file."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes import gateway_api, prefs_routes
from src.gateway_admission import Principal
from src.onboarding_progress import STEPS, OnboardingConflict

ORIGIN = {"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"}
CALL = "/api/v1/onboarding"


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    path = tmp_path / "prefs.json"
    monkeypatch.setattr(prefs_routes, "PREFS_FILE", str(path))
    prefs_routes._save_for_user("alice", {"theme": "dark"})
    prefs_routes._save_for_user("bob", {"theme": "light"})
    users = {"alice": {"created": 100.0}, "bob": {"created": 101.0}}

    def principal(request):
        identity = request.headers.get("x-fixture-owner")
        credential = request.headers.get("x-fixture-kind", "browser")
        return Principal(identity, credential)

    monkeypatch.setattr(gateway_api, "principal_for_chat_request", principal)
    monkeypatch.setattr(prefs_routes, "get_current_user", lambda request: principal(request).owner_id)

    def create_app():
        app = FastAPI()
        app.state.auth_manager = SimpleNamespace(users=users)
        app.include_router(gateway_api.router)
        app.include_router(prefs_routes.setup_prefs_routes())
        return app

    return create_app, users, path


def test_shared_checklist_skips_resumes_and_survives_app_restart(fixture):
    create_app, _, _ = fixture
    alice = ORIGIN | {"x-fixture-owner": "alice"}
    cli = {"x-fixture-owner": "alice", "x-fixture-kind": "bearer"}
    with TestClient(create_app()) as web:
        status = web.get(CALL, headers=alice)
        assert status.json() == {"status": "not_started", "reviewed": [], "revision": 0, "steps": list(STEPS)}
        assert status.headers["cache-control"] == "no-store"
        started = web.patch(CALL, headers=alice, json={"action": "resume", "revision": 0})
        assert started.json()["status"] == "in_progress"
        reviewed = web.patch(CALL, headers=alice, json={"action": "review", "step": "identity", "revision": 1})
        assert reviewed.json()["reviewed"] == ["identity"]
        early = web.patch(CALL, headers=alice, json={"action": "finish", "revision": 2})
        assert early.status_code == 409
        skipped = web.patch(CALL, headers=alice, json={"action": "skip", "revision": 2})
        assert skipped.json()["status"] == "skipped"

    with TestClient(create_app()) as restarted:
        current = restarted.get(CALL, headers=cli).json()
        assert current["status"] == "skipped" and current["reviewed"] == ["identity"]
        stale = restarted.patch(CALL, headers=cli, json={"action": "restart", "revision": 0})
        assert stale.status_code == 409
        resumed = restarted.patch(CALL, headers=cli, json={"action": "resume", "revision": current["revision"]})
        assert resumed.json()["status"] == "in_progress"
        assert resumed.json()["reviewed"] == ["identity"]
        state = resumed.json()
        for step in STEPS[1:]:
            reply = restarted.patch(CALL, headers=cli, json={
                "action": "review", "step": step, "revision": state["revision"],
            })
            assert reply.status_code == 200
            state = reply.json()
        finished = restarted.patch(CALL, headers=cli, json={"action": "finish", "revision": state["revision"]})
        assert finished.json()["status"] == "completed"
        reset = restarted.patch(CALL, headers=alice, json={
            "action": "restart", "revision": finished.json()["revision"],
        })
        assert reset.json()["reviewed"] == []
        assert reset.json()["status"] == "in_progress"
        bob = restarted.get(CALL, headers={"x-fixture-owner": "bob"})
        assert bob.json()["status"] == "not_started"
    assert prefs_routes._load_for_user("alice") == {"theme": "dark"}
    assert prefs_routes._load_for_user("bob") == {"theme": "light"}


def test_mutation_rejects_cross_origin_raw_writes_and_retired_account(fixture):
    create_app, users, _ = fixture
    alice = {"x-fixture-owner": "alice"}
    move = {"action": "skip", "revision": 0}
    with TestClient(create_app()) as client:
        assert client.patch(CALL, headers=alice, json=move).status_code == 403
        assert client.patch(CALL, headers=alice | {"Origin": "https://unrelated.invalid"}, json=move).status_code == 403
        assert client.patch(CALL, headers=alice | ORIGIN, json=move | {"owner": "bob"}).status_code == 422
        assert client.patch(CALL, headers=alice | ORIGIN, json=move | {"revision": False}).status_code == 422
        assert client.patch(CALL, headers=alice | ORIGIN, json=move | {"step": "tools"}).status_code == 422
        assert client.patch(CALL, headers=alice | ORIGIN, json=move | {"action": "review"}).status_code == 422
        assert client.patch(CALL, headers=alice | ORIGIN, json=move).status_code == 200
        assert client.put("/api/prefs/gateway_onboarding_v1", headers=alice, json={"value": None}).status_code == 400
        assert client.get("/api/prefs", headers=alice).json() == {"theme": "dark"}
        prefs_routes._save_for_user("alice", {"theme": "navy", "gateway_onboarding_v1": None})
        assert client.get(CALL, headers=alice).json()["status"] == "skipped"
        prefs_routes._save_for_user(None, {"theme": "black"})
        assert client.get(CALL, headers=alice).json()["status"] == "skipped"
        assert client.get(CALL).status_code == 401
        del users["alice"]
        assert client.get(CALL, headers=alice | {"x-fixture-kind": "bearer"}).status_code == 401
        users["alice"] = {"created": 150.0}
        assert client.get(CALL, headers=alice).json()["status"] == "not_started"
        assert client.patch(CALL, headers=alice | ORIGIN, json=move).status_code == 200
        with pytest.raises(ValueError):
            prefs_routes.update_onboarding_for_owner("alice", 100.0, **move, step=None)


def test_concurrent_same_revision_does_not_drop_other_preferences(fixture):
    _, _, _ = fixture
    ready = Barrier(3)

    def update(action):
        ready.wait(timeout=2)
        try:
            return prefs_routes.update_onboarding_for_owner("alice", 100.0, action=action, revision=0, step=None)
        except OnboardingConflict:
            return None

    def other():
        ready.wait(timeout=2)
        prefs_routes.set_user_preference("alice", "unrelated", True)

    with ThreadPoolExecutor(max_workers=3) as threads:
        first = threads.submit(update, "skip")
        second = threads.submit(update, "resume")
        third = threads.submit(other)
        assert sum(item.result(timeout=10) is not None for item in (first, second)) == 1
        third.result(timeout=10)
    assert prefs_routes.read_onboarding_for_owner("alice", 100.0).revision == 1
    assert prefs_routes._load_for_user("alice") == {"theme": "dark", "unrelated": True}


def test_corrupt_preferences_are_unavailable_not_overwritten(fixture):
    create_app, _, path = fixture
    path.write_text('{"_users":', encoding="utf-8")
    alice = ORIGIN | {"x-fixture-owner": "alice"}
    with TestClient(create_app()) as client:
        assert client.get(CALL, headers=alice).status_code == 503
        assert client.patch(CALL, headers=alice, json={"action": "skip", "revision": 0}).status_code == 503
        assert client.put("/api/prefs/theme", headers=alice, json={"value": "dark"}).status_code == 503
    assert path.read_text(encoding="utf-8") == '{"_users":'
