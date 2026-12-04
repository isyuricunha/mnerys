"""The default chat route must not invent a different saved endpoint/model pair."""

import json
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from routes import model_routes, prefs_routes
from src.database_schema import ModelEndpoint


def test_saved_chat_route_does_not_move_between_owners_or_endpoints(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'routes.sqlite'}")
    ModelEndpoint.__table__.create(engine)
    sessions = sessionmaker(bind=engine)
    prefs = tmp_path / "prefs.json"
    monkeypatch.setattr(prefs_routes, "PREFS_FILE", str(prefs))
    monkeypatch.setattr(model_routes, "SessionLocal", sessions)
    settings = {
        "default_endpoint_id": "shared",
        "default_model": "shared-model",
        "share_defaults_with_users": True,
    }
    monkeypatch.setattr(model_routes, "_load_settings", lambda: settings)

    def add(db, identifier, owner, model):
        db.add(ModelEndpoint(
            id=identifier, name=identifier, owner=owner,
            base_url=f"http://{identifier}.test/v1",
            cached_models=json.dumps([model]), is_enabled=True,
        ))

    try:
        with sessions.begin() as db:
            add(db, "owner-a-backup", "owner-a", "chosen-model")
            add(db, "owner-a-saved", "owner-a", "chosen-model")
            add(db, "owner-b-saved", "owner-b", "second-model")
            add(db, "shared", None, "shared-model")
        prefs_routes._save_for_user("owner-a", {"default_endpoint_id": "owner-a-saved", "default_model": "chosen-model"})
        prefs_routes._save_for_user("owner-b", {"default_endpoint_id": "owner-b-saved"})

        def read(owner):
            # A fresh app/client still resolves the persisted prefs and endpoint
            # state, without a provider client or credentials.
            app = FastAPI()
            app.state.auth_manager = SimpleNamespace(is_admin=lambda _: False)

            @app.middleware("http")
            async def owner_fixture(request, call_next):
                request.state.current_user = owner
                return await call_next(request)

            app.include_router(model_routes.setup_model_routes(model_discovery=None))
            with TestClient(app) as client:
                response = client.get("/api/default-chat")
            assert response.status_code == 200
            return response.json()

        def route(identifier, model):
            return {
                "endpoint_id": identifier, "endpoint_url": f"http://{identifier}.test/v1/chat/completions",
                "model": model,
            }

        unavailable = {"endpoint_id": "", "endpoint_url": "", "model": ""}
        assert read("owner-a") == route("owner-a-saved", "chosen-model")
        assert read("fresh-owner") == route("shared", "shared-model")
        settings["share_defaults_with_users"] = False
        assert read("fresh-owner") == unavailable
        with sessions.begin() as db:
            add(db, "new-owned", "fresh-owner", "first-model")
        assert read("fresh-owner") == route("new-owned", "first-model")
        settings["share_defaults_with_users"] = True
        with sessions.begin() as db:
            db.get(ModelEndpoint, "owner-a-saved").is_enabled = False
        assert read("owner-a") == unavailable
        assert read("owner-b") == route("owner-b-saved", "second-model")
        with sessions.begin() as db:
            db.get(ModelEndpoint, "shared").is_enabled = False
        assert read("fresh-owner") == unavailable
        with sessions.begin() as db:
            db.get(ModelEndpoint, "shared").is_enabled = True
        assert read("fresh-owner") == route("shared", "shared-model")
        # A stale endpoint ID that no longer belongs to its saved owner also
        # cannot carry the model to an unrelated eligible endpoint.
        with sessions.begin() as db:
            row = db.get(ModelEndpoint, "owner-a-saved")
            row.owner = "owner-b"
            row.is_enabled = True
        assert read("owner-a") == unavailable
        with sessions.begin() as db:
            db.get(ModelEndpoint, "owner-a-saved").owner = "owner-a"
        assert read("owner-a") == route("owner-a-saved", "chosen-model")
        assert prefs_routes._load_for_user("owner-a")["default_endpoint_id"] == "owner-a-saved"
        assert prefs_routes._load_for_user("owner-b") == {"default_endpoint_id": "owner-b-saved"}
    finally:
        engine.dispose()
