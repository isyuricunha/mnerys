"""Current conversation approval history, without client decision authority."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.database import GatewayApproval, GatewayTurn, GatewayTurnEvent, Session
from routes import gateway_api, turn_view_routes
from routes.auth_routes import SESSION_COOKIE
from src.gateway_turn_records import SqlTurnRecords
from tests.test_mnerys_turn_records_integration import records_engine


def test_web_and_cli_share_only_current_approval_history_without_writes(records_engine):
    factory, _ = records_engine
    records = SqlTurnRecords(factory, GatewayTurn, GatewayTurnEvent, GatewayApproval)
    sid = uuid4().hex
    current, previous = uuid4().hex, uuid4().hex
    owner = "approval-history-owner"
    with factory.begin() as db:
        db.add(Session(id=sid, owner=owner, name="A visible conversation", incarnation_id=current,
                       endpoint_url="http://127.0.0.1:9/v1", model="fixture"))

    def seed(incarnation, *, expires_in=120):
        turn, approval_id = uuid4().hex, uuid4().hex
        records.open_turn(owner=owner, session_id=sid, incarnation_id=incarnation, turn_id=turn)
        records.record_approval(
            approval_id=approval_id, owner=owner, session_id=sid, incarnation_id=incarnation,
            turn_id=turn, tool_name="manage_notes", operation_digest="internal-digest",
            resource_identity="private-resource-identity", effective_authority="private-authority",
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=expires_in),
        )
        return turn, approval_id

    old_turn, old_approval = seed(previous)
    turn, pending = seed(current)
    _, expired = seed(current, expires_in=-120)

    app = FastAPI()
    app.state.gateway_turn_records = records
    app.state.auth_manager = SimpleNamespace(get_username_for_token={
        "owner-browser-fixture": owner, "other-browser-fixture": "another-owner",
    }.get)
    app.include_router(gateway_api.router)
    app.include_router(turn_view_routes.router)

    @app.middleware("http")
    async def fixture_auth(request, call_next):
        credential = request.headers.get("Authorization")
        if credential in {"Bearer owner-fixture", "Bearer no-chat-fixture"}:
            request.state.current_user = "api"
            request.state.api_token = True
            request.state.api_token_owner = owner
            request.state.api_token_scopes = ["chat"] if credential == "Bearer owner-fixture" else []
        else:
            request.state.current_user = app.state.auth_manager.get_username_for_token(
                request.cookies.get(SESSION_COOKIE),
            )
        return await call_next(request)

    browser_path = f"/turns/{turn}/approvals"
    api_path = f"/api/v1/sessions/{sid}/approvals"
    headers = {"Authorization": "Bearer owner-fixture"}
    with TestClient(app) as client:
        data = client.get(api_path, headers=headers)
        assert data.status_code == 200
        rows = {row["approval_id"]: row for row in data.json()["approvals"]}
        assert set(rows) == {pending, expired}
        assert rows[pending]["status"] == "pending" and rows[expired]["status"] == "expired"
        assert "private-authority" not in data.text
        assert client.get(api_path).status_code == 401
        assert client.get(api_path, headers={"Authorization": "Bearer no-chat-fixture"}).status_code == 403
        assert client.get(browser_path, headers=headers).status_code == 401

        client.cookies.set(SESSION_COOKIE, "other-browser-fixture")
        assert client.get(browser_path).status_code == 404
        assert client.get(api_path).status_code == 404

        client.cookies.set(SESSION_COOKIE, "owner-browser-fixture")
        assert client.get(browser_path, headers=headers).status_code == 401
        assert client.get(f"/turns/{old_turn}/approvals").status_code == 404
        page = client.get(browser_path)
        assert page.status_code == 200
        assert "private, no-store" == page.headers["Cache-Control"]
        assert "no-referrer" == page.headers["Referrer-Policy"]
        assert pending in page.text and expired in page.text and old_approval not in page.text
        assert "manage_notes" in page.text and "Expired" in page.text
        assert "private-resource-identity" not in page.text and "internal-digest" not in page.text
        assert "<form" not in page.text and "<script" not in page.text

        with factory.begin() as db:
            assert db.get(GatewayApproval, expired).status == "pending"  # Expiry was display-only.
            db.get(Session, sid).incarnation_id = uuid4().hex
        assert client.get(browser_path).status_code == 404
        assert client.get(api_path, headers=headers).json() == {"approvals": []}
