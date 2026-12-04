"""Preference-only restores merge at write time and retain owner boundaries."""
import builtins
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from core import atomic_io
from routes import backup_routes, prefs_routes


def _setup(tmp_path, monkeypatch):
    path = tmp_path / "preferences.json"
    monkeypatch.setattr(prefs_routes, "PREFS_FILE", str(path))
    monkeypatch.setattr(backup_routes, "require_admin", lambda _request: None)
    monkeypatch.setattr(backup_routes, "get_current_user", lambda _request: "alice")
    app = FastAPI()
    app.include_router(backup_routes.setup_backup_routes(None, None, None))
    return app, path


def test_preference_restore_preserves_concurrent_unrelated_changes(tmp_path, monkeypatch):
    app, path = _setup(tmp_path, monkeypatch)
    prefs_routes._save_for_user("alice", {"theme": "old", "locale": "en"})
    prefs_routes._save_for_user("bob", {"theme": "other"})
    prefs_routes.update_onboarding_for_owner("alice", 100.0, action="resume", revision=0, step=None)
    concurrent_write = False

    def intercept_lock(filename, mode, *args, **kwargs):
        nonlocal concurrent_write
        if not concurrent_write and Path(filename) == path.with_suffix(".json.lock") and mode == "a+b":
            # Commit another client's edit just before the restore acquires
            # its filesystem lock. Both requests use the real atomic store.
            concurrent_write = True
            prefs_routes.set_user_preference("alice", "locale", "pt-BR")
        return builtins.open(filename, mode, *args, **kwargs)

    monkeypatch.setattr(atomic_io, "open", intercept_lock, raising=False)
    with TestClient(app) as client:
        reply = client.post("/api/import", json={"preferences": {
            "theme": "restored", "_users": {"bob": {}}, "gateway_onboarding_v1": None,
        }})
    assert concurrent_write
    assert reply.status_code == 200 and reply.json()["imported"] == ["preferences"]
    assert prefs_routes._load_for_user("alice") == {"theme": "restored", "locale": "pt-BR"}
    assert prefs_routes._load_for_user("bob") == {"theme": "other"}
    progress = prefs_routes.read_onboarding_for_owner("alice", 100.0)
    assert progress.status == "in_progress" and progress.revision == 1


def test_preference_restore_refuses_unreadable_owner_record(tmp_path, monkeypatch):
    app, path = _setup(tmp_path, monkeypatch)
    original = '{"_users":{"alice":null,"bob":{"theme":"other"}}}'
    path.write_text(original, encoding="utf-8")

    with TestClient(app) as client:
        reply = client.post("/api/import", json={"preferences": {"theme": "restored"}})

    assert reply.status_code == 503
    assert path.read_text(encoding="utf-8") == original


def test_ownerless_restore_keeps_the_named_foreground_policy_separate(tmp_path, monkeypatch):
    app, _path = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(backup_routes, "get_current_user", lambda _request: None)
    prefs_routes._save_for_user("alice", {"locale": "pt-BR", "foreground_fallback_enabled": False})
    prefs_routes._save_for_user("bob", {"locale": "en"})
    prefs_routes.update_onboarding_for_owner("alice", 100.0, action="skip", revision=0, step=None)
    with TestClient(app) as client:
        reply = client.post("/api/import", json={"preferences": {"foreground_fallback_enabled": True, "theme": "dark"}})

    assert reply.status_code == 200
    assert prefs_routes._load_for_user(None) == {
        "locale": "pt-BR", "theme": "dark", "foreground_fallback_enabled": True,
    }
    assert prefs_routes._load_for_user("alice") == {
        "locale": "pt-BR", "theme": "dark", "foreground_fallback_enabled": False,
    }
    assert prefs_routes.read_onboarding_for_owner("alice", 100.0).status == "skipped"
    assert prefs_routes._load_for_user("bob") == {"locale": "en"}
