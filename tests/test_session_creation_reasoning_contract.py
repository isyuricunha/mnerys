"""Focused regression: a new model route must not break chat session construction.

No database connection, provider request, or production data is used.
"""
from core.models import Session
from core.session_manager import SessionManager


def test_session_constructor_accepts_persisted_reasoning_effort():
    import inspect
    assert inspect.signature(Session).parameters["reasoning_effort"].kind is inspect.Parameter.KEYWORD_ONLY
    session = Session(
        id="test-id", name="Test", endpoint_url="https://example.com/v1",
        model="deepseek-v4-flash", thinking_mode="effort:max",
        reasoning_effort="max",
    )
    assert session.thinking_mode == "effort:max"
    assert session.reasoning_effort == "max"


def test_create_session_roundtrips_reasoning_without_touching_real_db(monkeypatch):
    import core.session_manager as manager_module
    import src.settings as settings

    class FakeDb:
        def __init__(self):
            self.added = []
            self.committed = False
        def add(self, item): self.added.append(item)
        def commit(self): self.committed = True
        def rollback(self): pass
        def close(self): pass

    fake = FakeDb()
    monkeypatch.setattr(manager_module, "SessionLocal", lambda: fake)
    monkeypatch.setattr(
        settings, "get_setting",
        lambda name, default=None: "max" if name == "default_reasoning_effort" else default,
    )

    manager = SessionManager.__new__(SessionManager)
    manager.sessions = {}
    result = manager.create_session(
        session_id="isolated-reasoning-test", name="Test", owner="test-owner",
        endpoint_url="https://gateway.example.com/v1", model="deepseek-v4-flash",
    )

    assert fake.committed is True
    assert len(fake.added) == 1
    assert fake.added[0].reasoning_effort == "max"
    assert fake.added[0].thinking_mode == "effort:max"
    assert result.reasoning_effort == "max"
    assert result.thinking_mode == "effort:max"
    assert manager.sessions[result.id] is result


def test_hydrated_session_copies_reasoning_from_existing_db_record():
    from core.database import Session as DbSession

    record = DbSession(
        id="sample", name="Example",
        endpoint_url="https://example.com/v1", model="model",
        reasoning_effort="high", thinking_mode="effort:high",
        headers={}, rag=False, archived=False,
    )
    manager = SessionManager.__new__(SessionManager)
    restored = manager._db_to_session_meta(record)
    assert restored.reasoning_effort == "high"
    assert restored.thinking_mode == "effort:high"
