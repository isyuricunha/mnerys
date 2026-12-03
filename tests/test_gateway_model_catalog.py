"""Real route and SQLite verify an owner can see only their model endpoints."""

from functools import partial

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import ModelEndpoint
from routes import gateway_api
from src.gateway_admission import Principal
from src.gateway_model_catalog import list_gateway_models


def test_gateway_model_catalog_respects_owner_and_redacts_url_and_credentials(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'catalog.db'}")
    ModelEndpoint.__table__.create(bind=engine)
    sessions = sessionmaker(bind=engine)
    with sessions.begin() as db:
        for label, owner, enabled in [
            ("shared", None, True), ("disabled", None, False),
            ("alice-only", "alice", True), ("bob-only", "bob", True),
        ]:
            db.add(ModelEndpoint(
                id=label, name=label, base_url=f"https://user:fixture-password@{label}.invalid/v1",
                owner=owner, is_enabled=enabled, cached_models=f'["{label}-model"]', api_key="fixture-private-key",
            ))
    app = FastAPI()
    app.include_router(gateway_api.router)
    app.state.model_discovery = partial(list_gateway_models, sessions)
    monkeypatch.setattr(gateway_api, "principal_for_chat_request", lambda request: Principal(
        request.headers.get("x-fixture-owner"), "browser",
    ))
    try:
        with TestClient(app) as client:
            for owner in ("alice", "bob"):
                response = client.get("/api/v1/models", headers={"x-fixture-owner": owner})
                assert response.status_code == 200
                assert response.json() == {"models": [
                    {"id": f"{owner}-only-model", "host": f"{owner}-only.invalid", "endpoint_id": f"{owner}-only"},
                    {"id": "shared-model", "host": "shared.invalid", "endpoint_id": "shared"},
                ]}
                assert "fixture-password" not in response.text
                assert "fixture-private-key" not in response.text
            assert client.get("/api/v1/models").status_code in (401, 403)
    finally:
        engine.dispose()


def test_catalog_read_failure_is_not_reported_as_an_empty_verified_catalog(monkeypatch):
    def unavailable(_owner):
        raise RuntimeError("fixture private failure")

    app = FastAPI()
    app.include_router(gateway_api.router)
    app.state.model_discovery = unavailable
    monkeypatch.setattr(gateway_api, "principal_for_chat_request", lambda _: Principal("alice", "browser"))
    with TestClient(app) as client:
        response = client.get("/api/v1/models")
    assert response.status_code == 503
    assert response.json() == {"detail": "Model discovery unavailable"}
