"""A JSON backup restores private items to the current installation's owner."""

import secrets

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from core.auth import AuthManager
from routes import backup_routes, prefs_routes
from services.memory.skills import SkillsManager, activation_eligible
from src.memory import MemoryManager
from src.owner_identity import DEFAULT_LOCAL_OWNER
from src.preset_manager import PresetManager


def _installation(path, monkeypatch):
    path.mkdir(exist_ok=True)
    monkeypatch.setattr(prefs_routes, "PREFS_FILE", str(path / "preferences.json"))
    # Redirect shared stores too; this test never reads or writes runtime data.
    monkeypatch.setattr(backup_routes, "load_settings", dict)
    monkeypatch.setattr(backup_routes, "load_features", dict)
    monkeypatch.setattr(backup_routes, "save_settings", lambda _value: None)
    monkeypatch.setattr(backup_routes, "save_features", lambda _value: None)

    memory = MemoryManager(str(path))
    skills = SkillsManager(str(path))
    auth = AuthManager(str(path / "auth.json"))
    app = FastAPI()
    app.state.auth_manager = auth

    @app.middleware("http")
    async def authenticate_fixture_cookie(request: Request, call_next):
        request.state.current_user = auth.get_username_for_token(request.cookies.get("fixture-session"))
        return await call_next(request)

    app.include_router(backup_routes.setup_backup_routes(memory, PresetManager(str(path)), skills))
    return app, auth, memory, skills


def _session(auth, username, *, admin=True):
    password = secrets.token_urlsafe(32)
    assert auth.create_user(username, password, is_admin=admin)
    token = auth.create_session(username, password)
    assert token
    return {"fixture-session": token}


def test_authenticated_restore_rehomes_private_records_and_preserves_draft_state(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    source, auth, source_memory, source_skills = _installation(tmp_path / "source", monkeypatch)
    original = source_memory.add_entry("Synthetic profile preference", owner="source-account")
    source_memory.save([original])
    source_skills.add_skill(title="Synthetic reference", owner="source-account", source="user", status="draft")
    source_skills.add_skill(title="Synthetic previously reviewed", owner="source-account", source="user", status="published")
    with TestClient(source, cookies=_session(auth, "source-account")) as client:
        response = client.get("/api/export")
        assert response.status_code == 200
        bundle = response.json()

    path = tmp_path / "destination"
    target, auth, memory, skills = _installation(path, monkeypatch)
    other = memory.add_entry("Unrelated installation preference", owner="other-account")
    memory.save([other])
    unrelated = skills.add_skill(title="Unrelated skill", owner="other-account", source="user", status="published")
    target_cookie = _session(auth, "target-account")
    with TestClient(target, cookies=_session(auth, "non-admin", admin=False)) as client:
        assert client.post("/api/import", json=bundle).status_code == 403
    with TestClient(target, cookies=target_cookie) as client:
        restored = client.post("/api/import", json=bundle)
        assert restored.status_code == 200
        assert restored.json()["imported"][:2] == ["1 memories", "2 skills"]
        repeated = client.post("/api/import", json=bundle)
        assert repeated.status_code == 200
        assert repeated.json()["imported"][:2] == ["0 memories", "0 skills"]

    # Read fresh on-disk stores, not references created by the request.
    memory = MemoryManager(str(path))
    skills = SkillsManager(str(path))
    assert [(r["id"], r["text"]) for r in memory.load(owner="target-account")] == [(original["id"], original["text"])]
    assert memory.load(owner="source-account") == []
    assert [(r["id"], r["text"]) for r in memory.load(owner="other-account")] == [(other["id"], other["text"])]
    restored_skills = skills.load(owner="target-account")
    assert {s["title"]: s["status"] for s in restored_skills} == {
        "Synthetic reference": "draft",
        "Synthetic previously reviewed": "draft",
    }
    for skill in restored_skills:
        assert not activation_eligible(skill, auto_approve=True, min_confidence=0.0)
        assert not activation_eligible(skill, auto_approve=False, min_confidence=0.0)
    assert skills.load(owner="source-account") == []
    assert [(s["id"], s["status"]) for s in skills.load(owner="other-account")] == [(unrelated["id"], "published")]


def test_explicit_no_login_restore_uses_local_owner(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    app, _auth, memory, skills = _installation(tmp_path, monkeypatch)
    with TestClient(app) as client:
        response = client.post("/api/import", json={
            "memories": [{"text": "Synthetic offline preference", "owner": "former-account"}],
            "skills": [{"title": "Synthetic offline skill", "owner": "former-account", "status": "draft"}],
        })
    assert response.status_code == 200
    assert len(memory.load(owner=DEFAULT_LOCAL_OWNER)) == 1
    assert len(skills.load(owner=DEFAULT_LOCAL_OWNER)) == 1
    assert memory.load(owner="former-account") == []
    assert skills.load(owner="former-account") == []


def test_restore_preserves_same_account_skill_status_without_reusing_a_memory_id(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    app, auth, memory, skills = _installation(tmp_path, monkeypatch)
    unrelated = memory.add_entry("Existing destination entry", owner="other-account")
    memory.save([unrelated])
    with TestClient(app, cookies=_session(auth, "target-account")) as client:
        response = client.post("/api/import", json={
            "memories": [
                {"id": unrelated["id"], "text": "Separate saved entry", "owner": "target-account"},
            ],
            "skills": [
                {"title": "Previously published", "owner": "target-account", "status": "published"},
                {"title": "Still a draft", "owner": "target-account", "status": "draft"},
            ],
        })
    assert response.status_code == 200
    owned, = memory.load(owner="target-account")
    assert owned["id"] != unrelated["id"]
    other, = memory.load(owner="other-account")
    assert other["id"] == unrelated["id"]
    assert other["text"] == unrelated["text"]
    assert {s["title"]: s["status"] for s in skills.load(owner="target-account")} == {
        "Previously published": "published",
        "Still a draft": "draft",
    }
