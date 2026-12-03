"""Recover synthetic Gateway state with the native PostgreSQL 17 archive format."""

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from core.database import (
    Base, ChatMessage, GatewayApproval, GatewayTurn, GatewayTurnEvent,
    NotificationLog, ScheduledTask, Session, TaskRun,
)
from src.gateway_reminders import GatewayReminders
from src.gateway_turn_records import SqlTurnRecords

_NOW = datetime(2081, 1, 3, 12, 0)


def _isolated_url(value, *, role, database):
    url = make_url(value)
    if (
        url.drivername != "postgresql+psycopg2" or url.host != "127.0.0.1" or not url.port
        or url.username != role or url.database != database or url.query
    ):
        raise RuntimeError("The restore drill requires its dedicated loopback databases and roles")
    return url


def _verify_target(engine, url):
    with engine.connect() as connection:
        actual = connection.execute(text("""
            SELECT current_database(), current_user, current_setting('server_version_num'),
                   (SELECT rolsuper FROM pg_roles WHERE rolname = current_user)
        """)).one()
        if actual[:2] != (url.database, url.username) or not 170000 <= int(actual[2]) < 180000 or actual[3]:
            raise RuntimeError("Unexpected database, role or server in restore drill")
        if inspect(connection).get_table_names(schema="public"):
            raise RuntimeError("The restore drill will not write into a nonempty database")


def _native_cli(operation, url, *args, input_data=None):
    env = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
    env["PGPASSWORD"] = url.password or ""
    env["PGCONNECT_TIMEOUT"] = "5"
    container = os.environ.get("MNERYS_M7_PG_CI_CONTAINER")
    if container:
        if os.environ.get("GITHUB_ACTIONS") != "true" or not re.fullmatch(r"mnerys-pg17-ci-[0-9]+-[0-9]+", container):
            raise RuntimeError("Expected the isolated GitHub Actions PostgreSQL container")
        command = ["docker", "exec", "-i", "--env", "PGPASSWORD", "--env", "PGCONNECT_TIMEOUT", container, operation]
        port = 5432
    else:
        binary_dir = os.environ.get("MNERYS_M7_PG_BIN_DIR")
        executable = str(Path(binary_dir) / operation) if binary_dir else shutil.which(operation)
        if executable is None:
            raise RuntimeError("PostgreSQL 17 clients are required when the drill is enabled")
        command, port = [executable], url.port
    version = subprocess.run(command + ["--version"], capture_output=True, env=env, timeout=10, check=True)
    assert re.search(rb"\(PostgreSQL\) 17(?:\.|$)", version.stdout.strip()), "Expected native PostgreSQL 17 clients"
    probe = subprocess.run(
        command + ["--host", "127.0.0.1", "--port", str(port), "--username", url.username,
                   "--dbname", url.database, "--no-password", *args],
        input=input_data, capture_output=True, env=env, timeout=60,
    )
    if probe.returncode:
        # Do not include process arguments, credential variables or archive contents in logs.
        raise AssertionError(f"{operation} failed for the disposable fixture (exit {probe.returncode})")
    return probe.stdout


def _turns(factory):
    return SqlTurnRecords(factory, GatewayTurn, GatewayTurnEvent, GatewayApproval)


def _reminders(factory):
    return GatewayReminders(factory, {"alice": 100.0}.get)


def _seed(source):
    with source.begin() as db:
        db.add(Session(id="conversation", owner="alice", incarnation_id="exact-epoch",
                       name="Restore fixture", endpoint_url="http://127.0.0.1:9/v1", model="vendor/fixture",
                       reasoning_effort="high", revision=7))
        for sid, name, owner, archived in (
            ("archived-chat", "Archived fixture", "alice", True),
            ("internal-task", "[Task] Skills Audit", "alice", False),
            ("legacy-chat", "Unclaimed fixture", None, False),
            ("other-chat", "Other owner", "bob", False),
        ):
            db.add(Session(id=sid, name=name, owner=owner, archived=archived,
                           incarnation_id=sid, endpoint_url="http://127.0.0.1:9/v1", model="vendor/fixture"))
        db.flush()
        db.add(ChatMessage(id="fixture-user-text", session_id="conversation", role="user",
                           content="Saved input.", meta_data='{"source":"restore-drill"}',
                           timestamp=_NOW.replace(tzinfo=None)))
        db.add(ChatMessage(id="fixture-web-text", session_id="conversation", role="assistant",
                           content="Saved Web answer.", timestamp=(_NOW + timedelta(seconds=1)).replace(tzinfo=None)))
    records = _turns(source)
    records.open_turn(turn_id="saved-turn", session_id="conversation", owner="alice", incarnation_id="exact-epoch")
    records.append_event(turn_id="saved-turn", owner="alice", sequence=1, kind="message.final",
                         payload={"text": "Saved answer."})
    records.finalize_turn(turn_id="saved-turn", owner="alice", status="completed")
    records.open_turn(turn_id="web-turn", session_id="conversation", owner="alice",
                      incarnation_id="exact-epoch", policy_version="web-recovery-v1")
    records.finalize_with_event(turn_id="web-turn", owner="alice", status="completed",
                                kind="turn.completed", payload={"assistant_receipt": "fixture-web-text"})
    records.open_turn(turn_id="stale-turn", session_id="conversation", owner="alice", incarnation_id="exact-epoch")
    scheduled = _reminders(source)
    plan = {"owner": "alice", "epoch": 100.0, "name": "Recovery fixture",
            "message": "In-app receipt.", "scheduled_at": _NOW + timedelta(minutes=5), "now": _NOW}
    delivered, _ = scheduled.create(key="first-delivered", **plan)
    pending, _ = scheduled.create(key="second-pending", **plan)
    moved = scheduled.reschedule(pending["id"], owner="alice", epoch=100.0, expected_revision=0,
                                 scheduled_at=_NOW + timedelta(minutes=10), now=_NOW)
    assert moved["status"] == "active" and moved["revision"] == 1
    assert [note.task_id for note in scheduled.dispatch(_NOW + timedelta(minutes=5))] == [delivered["id"]]
    return delivered["id"], pending["id"]


def _mapped_counts(engine):
    with engine.connect() as connection:
        return {table.name: connection.scalar(select(func.count()).select_from(table))
                for table in Base.metadata.sorted_tables}


def test_pg17_custom_archive_restores_exact_gateway_results_without_repeating_receipts(monkeypatch):
    source_dsn, target_dsn = (os.environ.get(f"MNERYS_M7_PG_{target}_URL") for target in ("SOURCE", "TARGET"))
    if not source_dsn and not target_dsn:
        pytest.skip("Dedicated PostgreSQL 17 restore fixture not supplied")
    if not source_dsn or not target_dsn:
        pytest.fail("The PostgreSQL restore drill needs both isolated fixture URLs")
    source_url = _isolated_url(source_dsn, role="mnerys_m7_src", database="mnerys_m7_src")
    target_url = _isolated_url(target_dsn, role="mnerys_m7_dst", database="mnerys_m7_dst")
    assert source_url.port == target_url.port
    source_engine, target_engine = (create_engine(url, hide_parameters=True) for url in (source_url, target_url))
    try:
        _verify_target(source_engine, source_url)
        _verify_target(target_engine, target_url)
        Base.metadata.create_all(source_engine)
        source = sessionmaker(bind=source_engine)
        delivered, pending = _seed(source)
        baseline = _mapped_counts(source_engine)

        archive = _native_cli("pg_dump", source_url, "--format=custom", "--no-owner", "--no-privileges")
        assert archive.startswith(b"PGDMP")
        _native_cli("pg_restore", target_url, "--single-transaction", "--no-owner", "--no-privileges", input_data=archive)
        assert _mapped_counts(target_engine) == baseline
        with pytest.raises(RuntimeError, match="nonempty"):
            _verify_target(target_engine, target_url)

        restored = sessionmaker(bind=target_engine)
        with restored() as db:
            row = db.get(Session, "conversation")
            assert (row.owner, row.incarnation_id, row.model, row.reasoning_effort, row.revision) == (
                "alice", "exact-epoch", "vendor/fixture", "high", 7,
            )
            assert db.get(ChatMessage, "fixture-user-text").content == "Saved input."
            assert db.query(NotificationLog).filter_by(task_id=delivered).one().body == "In-app receipt."
            assert db.query(TaskRun).filter_by(task_id=pending).count() == 0
        with pytest.raises(IntegrityError), restored.begin() as db:
            db.add(ChatMessage(id="missing-parent", session_id="absent", role="user", content="Rejected."))

        from core import database
        from src.gateway_session_export import read_session_export
        from src.gateway_session_store import list_owner_sessions, read_session_limits_route

        with monkeypatch.context() as patch:
            patch.setattr(database, "SessionLocal", restored)
            saved_export = read_session_export("conversation", owner="alice")
            assert list_owner_sessions("alice") == [
                {"id": "conversation", "name": "Restore fixture", "model": "vendor/fixture", "mode": "chat"},
            ]
            assert [row["id"] for row in list_owner_sessions("bob")] == ["other-chat"]
            limits_route = read_session_limits_route("conversation", owner="alice", incarnation_id="exact-epoch")
            assert (limits_route.model, limits_route.revision) == ("vendor/fixture", 7)
        assert saved_export["messages"] == [
            {"role": "user", "content": "Saved input."},
            {"role": "assistant", "content": "Saved Web answer."},
        ]

        records = _turns(restored)
        assert records.read_current_session_turn_view(turn_id="saved-turn", owner="alice") == {
            "status": "completed", "text": "Saved answer.",
        }
        assert records.read_current_session_turn_view(turn_id="saved-turn", owner="bob") is None
        assert records.read_current_session_turn_view(turn_id="web-turn", owner="alice") == {
            "status": "completed", "text": "Saved Web answer.",
        }
        assert records.read_current_session_turn_view(turn_id="web-turn", owner="bob") is None
        assert {row["turn_id"] for row in records.list_current_session_turns(
            session_id="conversation", owner="alice", limit=25,
        )} == {"saved-turn", "web-turn", "stale-turn"}
        with restored.begin() as db:
            db.delete(db.get(ChatMessage, "fixture-web-text"))
        assert records.read_current_session_turn_view(turn_id="web-turn", owner="alice") == {
            "status": "completed", "text": None,
        }
        with source() as db:
            assert db.get(ChatMessage, "fixture-web-text").content == "Saved Web answer."
        assert records.interrupt_stale_turns(before=datetime.now(timezone.utc) + timedelta(seconds=1)) == 1
        assert records.read_turn(turn_id="stale-turn", owner="alice")["status"] == "interrupted"
        assert records.read_turn(turn_id="saved-turn", owner="alice")["status"] == "completed"

        scheduler = _reminders(restored)
        assert scheduler.dispatch(_NOW + timedelta(minutes=5)) == []
        assert [item.task_id for item in scheduler.dispatch(_NOW + timedelta(minutes=10))] == [pending]
        assert scheduler.dispatch(_NOW + timedelta(minutes=10)) == []
        with restored() as db:
            assert db.query(ScheduledTask).filter_by(status="completed").count() == 2
            assert db.query(NotificationLog).count() == db.query(TaskRun).count() == 2
        assert _mapped_counts(source_engine) == baseline  # The drill never cut over the source.
    finally:
        target_engine.dispose()
        source_engine.dispose()
