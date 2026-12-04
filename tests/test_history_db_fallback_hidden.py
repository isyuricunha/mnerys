"""Persisted Web history filters hidden rows before display, without hydration."""

from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.database import ChatMessage, Session
from routes.history import history_routes
from src.gateway_admission import GatewayAdmission, Principal, SessionOwnership
from tests.test_history_display_model_hydration import _database, _seed_session


def test_persisted_history_filters_hidden_rows_in_archive_preview(monkeypatch):
    engine, factory = _database()
    _seed_session(factory, message_count=2)
    with factory.begin() as db:
        db.get(Session, "session-1").archived = True
        db.get(ChatMessage, "message-1").meta_data = '{"hidden":true}'

    class DisplayOnlyManager:
        def get_session(self, session_id):
            raise AssertionError("A saved preview must not hydrate model context")

    principal = Principal("alice", "browser")
    proof = GatewayAdmission().admit(principal, "session-1", lambda _: SessionOwnership("alice"))
    monkeypatch.setattr(history_routes, "SessionLocal", factory)
    monkeypatch.setattr(history_routes, "_verify_session_owner", lambda *_args: proof)
    app = FastAPI()
    app.include_router(history_routes.setup_history_routes(DisplayOnlyManager()))
    try:
        with TestClient(app) as client:
            for query in ("", "?limit=2"):
                response = client.get(f"/api/history/session-1{query}")
                assert response.status_code == 200
                assert response.json()["archived"] is True
                assert [row["content"] for row in response.json()["history"]] == ["content-0"]
        with factory() as db:
            assert db.get(ChatMessage, "message-1").content == "content-1"
    finally:
        engine.dispose()
