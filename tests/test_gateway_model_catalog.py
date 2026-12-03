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


def test_gateway_catalog_matches_pins_and_hides_without_contacting_provider(monkeypatch, tmp_path):
    from src import llm_core

    def unexpected_probe(*_args, **_kwargs):
        raise AssertionError("passive discovery must not call a provider")

    monkeypatch.setattr(llm_core, "list_model_ids", unexpected_probe)
    engine = create_engine(f"sqlite:///{tmp_path / 'picker-models.db'}")
    ModelEndpoint.__table__.create(bind=engine)
    sessions = sessionmaker(bind=engine)
    endpoints = [
        ("pinned", "https://pinned.invalid/v1", "api", '["old"]', '["vendor/new"]', None, "alice"),
        ("empty", "https://empty.invalid/v1", "api", '["hidden"]', "[]", None, "alice"),
        ("local", "http://localhost:5191", "local", '["a","b"]', '["c"]', '["b"]', None),
        ("subscription", "https://chatgpt.com/backend-api/codex", "api", '["owned-model"]', None, None, None),
    ]
    try:
        with sessions.begin() as db:
            for label, url, kind, cached, pinned, hidden, owner in endpoints:
                db.add(ModelEndpoint(
                    id=label, name=label, base_url=url, endpoint_kind=kind, is_enabled=True,
                    cached_models=cached, pinned_models=pinned, hidden_models=hidden, owner=owner,
                ))
        assert [(row["endpoint_id"], row["id"]) for row in list_gateway_models(sessions, "alice")] == [
            ("local", "a"), ("local", "c"), ("pinned", "vendor/new"),
        ]
    finally:
        engine.dispose()
