"""Visibility and scope of the common saved-transcript search projection."""

import json

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from core.database import Base, ChatMessage, Session
from mnerys_cli.client import GatewayClient
from mnerys_cli.errors import MnerysCliError
from src import gateway_session_search as search
from src.gateway_session_store import SessionStoreError
from tests.test_mnerys_gateway_text_sqlite_integration import isolated_legacy_session_database


@pytest.fixture
def database(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'fixture.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(search.database, "SessionLocal", factory)
    try:
        yield factory
    finally:
        engine.dispose()


def _session(db, sid, *, owner="alice", title="Garden fixture", archived=False, folder=None):
    db.add(Session(id=sid, owner=owner, name=title, archived=archived, folder=folder,
                   endpoint_url="https://example.invalid/v1", model="fixture"))


def _message(db, sid, mid, content, *, metadata=None, role="user"):
    db.add(ChatMessage(id=mid, session_id=sid, role=role, content=content, meta_data=metadata))


def test_search_matches_visible_messages_for_the_active_owner(database):
    with database.begin() as db:
        _session(db, "ordinary")
        _session(db, "archived", archived=True)
        _session(db, "legacy", owner=None)
        _session(db, "someone-else", owner="bob")
        _session(db, "internal-template", title="Incognito")
        _session(db, "assistant-workspace", folder="Assistant")
        db.flush()
        _message(db, "ordinary", "plain", "ÁGUA para a lavanda.")
        _message(db, "ordinary", "blocked-hidden", "Água de teste.", metadata='{"hidden": true}')
        _message(db, "ordinary", "blocked-metadata", "Água de teste.", metadata="not JSON")
        _message(db, "ordinary", "blocked-role", "Água de teste.", role="tool")
        _message(db, "ordinary", "rendered", json.dumps([
            {"type": "text", "text": "Outra água de teste."},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]))
        for sid in ("archived", "legacy", "someone-else", "internal-template", "assistant-workspace"):
            _message(db, sid, "ignored-" + sid, "Água de teste.")

    results = search.search_saved_messages("água", owner="alice")
    assert results["partial"] is False
    assert {hit["message_id"] for hit in results["results"]} == {"plain", "rendered"}
    assert all(hit["session_id"] == "ordinary" for hit in results["results"])
    assert "base64" not in json.dumps(results)


def test_candidate_bound_is_reported_as_partial(database, monkeypatch):
    monkeypatch.setattr(search, "_CANDIDATE_LIMIT", 2)
    with database.begin() as db:
        _session(db, "ordinary")
        db.flush()
        for i in range(4):
            _message(db, "ordinary", f"msg-{i}", "Lavender")
    response = search.search_saved_messages("lavender", owner="alice", limit=5)
    assert response["partial"] is True and len(response["results"]) == 2


def test_search_reports_oversize_candidate_as_partial_not_a_complete_miss(database, monkeypatch):
    monkeypatch.setattr(search, "_MAX_SOURCE_CHARS", 10)
    with database.begin() as db:
        _session(db, "ordinary")
        db.flush()
        _message(db, "ordinary", "item", "Lavender in a terracotta pot.")
    assert search.search_saved_messages("lavender", owner="alice") == {"results": [], "partial": True}


def test_search_fails_closed_if_owner_or_storage_unavailable(database, monkeypatch):
    with pytest.raises(SessionStoreError) as no_owner:
        search.search_saved_messages("lavender", owner=None)
    assert no_owner.value.status_code == 401

    def unavailable():
        raise SQLAlchemyError("fixture storage is unavailable")

    monkeypatch.setattr(search.database, "SessionLocal", unavailable)
    with pytest.raises(SessionStoreError) as storage:
        search.search_saved_messages("lavender", owner="alice")
    assert storage.value.status_code == 503


def test_search_is_literal_and_unicode_aware_on_configured_backend(isolated_legacy_session_database, monkeypatch):
    _session_model, _manager, engine, *_ = isolated_legacy_session_database
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(search.database, "SessionLocal", factory)
    with factory.begin() as db:
        _session(db, "garden", owner="search-fixture-owner")
        _session(db, "garden-archive", owner="search-fixture-owner", archived=True)
        _session(db, "unclaimed-archive", owner=None, archived=True)
        _session(db, "other-archive", owner="other-owner", archived=True)
        _session(db, "internal-archive", owner="search-fixture-owner", archived=True, folder="Assistant")
        db.flush()
        _message(db, "garden", "exact", "Use ÁGUA a 50% na lavanda.")
        _message(db, "garden", "other", "Use AGUA a 500 na lavanda.")
        for sid in ("garden-archive", "unclaimed-archive", "other-archive", "internal-archive"):
            _message(db, sid, sid + "-message", "ÁGUA a 50% na lavanda.")
        _message(db, "garden-archive", "hidden-archive", "Água a 50% na lavanda.", metadata='{"hidden":true}')
    exact = search.search_saved_messages("água a 50%", owner="search-fixture-owner")
    assert [hit["message_id"] for hit in exact["results"]] == ["exact"]
    literal = search.search_saved_messages("50% na lavanda", owner="search-fixture-owner")
    assert [hit["message_id"] for hit in literal["results"]] == ["exact"]
    archived = search.search_saved_messages("água a 50%", owner="search-fixture-owner", archived=True)
    assert archived["archived"] is True
    assert [hit["message_id"] for hit in archived["results"]] == ["garden-archive-message"]
    with pytest.raises(SessionStoreError) as no_owner:
        search.search_saved_messages("lavanda", owner=None, local_single_user=True, archived=True)
    assert no_owner.value.status_code == 401


@pytest.mark.parametrize("archived,receipt", ((True, {}), (True, {"archived": False}), (False, {"archived": True})))
def test_cli_refuses_search_results_from_an_unconfirmed_scope(archived, receipt):
    def respond(request):
        body = json.loads(request.content)
        assert body.get("archived", False) is archived
        assert request.url.path == "/api/v1/sessions/search"
        return httpx.Response(200, json={"results": [], "partial": False, **receipt})

    with GatewayClient("https://fixture.invalid", "search-fixture", transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(MnerysCliError, match="search"):
            client.search_sessions("lavender", limit=5, archived=archived)
