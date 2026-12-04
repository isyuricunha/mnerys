"""Reminder summaries distinguish scheduled time from persisted in-app receipts."""

from datetime import timedelta

from core.database import NotificationLog
from tests.test_gateway_reminders import NOW, _create, service
from tests.test_mnerys_gateway_text_sqlite_integration import isolated_legacy_session_database


def test_persisted_notice_time_not_inferred_from_the_schedule(service):
    adapter, factory, _accounts, _engine = service
    planned, _ = _create(adapter)
    waiting, _ = _create(adapter, key="future-reminder", scheduled_at=NOW + timedelta(hours=2))
    notices = adapter.dispatch(NOW + timedelta(minutes=7))
    assert len(notices) == 1
    delivered = notices[0]
    rows = {row["id"]: row for row in adapter.list_for_owner(owner="alice", epoch=100, limit=5)["reminders"]}
    assert rows[planned["id"]]["status"] == "completed"
    assert rows[planned["id"]]["scheduled_at"] == planned["scheduled_at"]
    assert rows[planned["id"]]["receipt_recorded_at"] == delivered.timestamp
    assert rows[planned["id"]]["scheduled_at"] != delivered.timestamp
    assert "receipt_recorded_at" not in rows[waiting["id"]]
    assert adapter.list_for_owner(owner="bob", epoch=200, limit=5)["reminders"] == []
    with factory.begin() as db:
        db.delete(db.get(NotificationLog, delivered.id))
    saved = {row["id"]: row for row in adapter.list_for_owner(owner="alice", epoch=100, limit=5)["reminders"]}
    assert saved[planned["id"]]["status"] == "completed"
    assert "receipt_recorded_at" not in saved[planned["id"]]
