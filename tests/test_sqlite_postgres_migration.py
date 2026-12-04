"""Safety and PostgreSQL 17 integration coverage for SQLite main-DB migration."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.engine import make_url

from scripts.migrate_sqlite_to_postgres import (
    MigrationError,
    check_encrypted_storage,
    migrate,
    storage_tables,
    verify_target_url,
)


def test_migration_never_accepts_non_postgresql_targets():
    with pytest.raises(MigrationError, match="PostgreSQL"):
        verify_target_url("sqlite:///example.db")
    with pytest.raises(MigrationError, match="required"):
        verify_target_url("")


def test_migration_requires_explicit_writer_shutdown(tmp_path):
    with pytest.raises(MigrationError, match="sole application writer"):
        migrate(tmp_path / "app.db",
                "postgresql+psycopg2://tester:<REDACTED>@db.example.com/mnerys_test_example",
                apply=True)


def test_migration_without_data_dir_is_blocked(tmp_path, monkeypatch):
    monkeypatch.delenv("ODYSSEUS_DATA_DIR", raising=False)
    with pytest.raises(MigrationError, match="ODYSSEUS_DATA_DIR"):
        migrate(tmp_path / "app.db",
                "postgresql+psycopg2://tester:<REDACTED>@db.example.com/mnerys_test_example",
                apply=False)


def test_migration_help_never_bootstraps_the_configured_application_database(tmp_path):
    directory = tmp_path / "data"
    directory.mkdir()
    db = directory / "should-not-initialize.db"
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-m", "scripts.migrate_sqlite_to_postgres", "--help"],
        env={
            **os.environ, "PYTHONPATH": str(root), "ODYSSEUS_DATA_DIR": str(directory),
            "DATABASE_URL": f"sqlite:///{db}", "PYTHON_DOTENV_DISABLED": "1",
        },
        cwd=tmp_path, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0 and "--writer-stopped" in result.stdout
    assert not db.exists()


def test_storage_projection_rejects_nonempty_plaintext_in_encrypted_fields():
    from src.database_schema import Base, EncryptedText

    engine = create_engine("sqlite://")
    try:
        Base.metadata.create_all(engine)
        tables = storage_tables()
        assert isinstance(Base.metadata.tables["model_endpoints"].c.api_key.type, EncryptedText)
        endpoint_storage = next(table for table in tables if table.name == "model_endpoints")
        with engine.begin() as conn:
            conn.execute(endpoint_storage.insert(), {
                "id": "synthetic", "name": "fixture", "base_url": "http://127.0.0.1:9",
                "api_key": "unencrypted-fixture",
            })
            with pytest.raises(MigrationError, match=r"model_endpoints.api_key contains legacy plaintext"):
                check_encrypted_storage(conn, tables)
            conn.execute(text("UPDATE model_endpoints SET api_key = ''"))
            check_encrypted_storage(conn, tables)
    finally:
        engine.dispose()


def test_migrate_synthetic_sqlite_to_pg17(tmp_path, monkeypatch):
    url = os.environ.get("MNERYS_TEST_PG_MIGRATION_URL")
    if not url:
        pytest.skip("Requires the dedicated disposable PostgreSQL 17 migration target")
    parsed = make_url(url)
    if (
        parsed.get_backend_name() != "postgresql"
        or parsed.database != "mnerys_test_migration"
        or parsed.username != "mnerys_test_migration"
        or parsed.host not in {"localhost", "127.0.0.1"}
        or not 1024 <= int(parsed.port or 0) <= 65535
        or parsed.query
    ):
        pytest.fail("Refusing non-isolated PostgreSQL migration target")

    from src.database_schema import Base, ChatMessage, Session, UserTool, UserToolData
    private_dir = tmp_path / "data"
    private_dir.mkdir()
    sqlite_file = private_dir / "app.db"
    monkeypatch.setenv("ODYSSEUS_DATA_DIR", str(private_dir))
    source_engine = create_engine("sqlite:///" + str(sqlite_file))
    Base.metadata.create_all(source_engine)
    with source_engine.begin() as conn:
        conn.execute(
            Session.__table__.insert(),
            {
                "id": "synthetic-session",
                "name": "Example session",
                "endpoint_url": "https://example.com/v1",
                "model": "test",
                "owner": "tester",
            },
        )
        conn.execute(
            ChatMessage.__table__.insert(),
            {
                "id": "synthetic-message",
                "session_id": "synthetic-session",
                "role": "user",
                "content": "Only a synthetic test record",
            },
        )
        conn.execute(UserTool.__table__.insert(), {
            "id": "synthetic-tool", "name": "Inert fixture", "html_content": "",
        })
        conn.execute(UserToolData.__table__.insert(), [
            {"id": 1, "tool_id": "synthetic-tool", "key": "first", "value": "preserve"},
            {"id": 7, "tool_id": "synthetic-tool", "key": "later", "value": "preserve"},
        ])
    # Even a valid copied row can leave no free generated ID. Its refusal
    # must roll back the newly created database objects, not just the rows.
    with source_engine.begin() as conn:
        conn.execute(UserToolData.__table__.insert(), {
            "id": 2**31 - 1, "tool_id": "synthetic-tool", "key": "exhausted",
        })
    blocked_source = sqlite_file.read_bytes()
    with pytest.raises(MigrationError, match="exhaust the PostgreSQL ID generator"):
        migrate(sqlite_file, url, apply=True, writer_stopped=True)
    assert sqlite_file.read_bytes() == blocked_source
    postgres = create_engine(url)
    try:
        with postgres.connect() as conn:
            assert inspect(conn).get_table_names() == []
            assert inspect(conn).get_sequence_names() == []
    finally:
        postgres.dispose()

    with source_engine.begin() as conn:
        conn.execute(UserToolData.__table__.delete().where(UserToolData.__table__.c.id == 2**31 - 1))
    source_engine.dispose()
    original = sqlite_file.read_bytes()

    check = migrate(sqlite_file, url, apply=False)
    assert check["result"] == "validated"
    assert check["target_unchanged"] is True
    assert check["rows"] >= 2

    verified = migrate(sqlite_file, url, apply=True, writer_stopped=True)
    assert verified["result"] == "migrated"
    assert verified["source_unchanged"] is True
    assert verified["rows_verified"] == check["rows"]

    # Isolation is a harness property, not permission for the migrator to
    # replace a populated database. The successfully copied data stays put.
    with pytest.raises(MigrationError, match="target is not empty"):
        migrate(sqlite_file, url, apply=True, writer_stopped=True)

    postgres = create_engine(url)
    with postgres.begin() as conn:
        assert inspect(conn).has_table("sessions")
        saved = conn.execute(select(Session.__table__).where(
            Session.__table__.c.id == "synthetic-session"
        )).mappings().one()
        assert saved["owner"] == "tester"
        message = conn.execute(select(ChatMessage.__table__).where(
            ChatMessage.__table__.c.id == "synthetic-message"
        )).mappings().one()
        assert message["content"] == "Only a synthetic test record"
        table = UserToolData.__table__
        assert conn.execute(select(table.c.id, table.c.key).order_by(table.c.id)).all() == [
            (1, "first"), (7, "later"),
        ]
        assert conn.scalar(table.insert().values(
            tool_id="synthetic-tool", key="new", value="post-migration write",
        ).returning(table.c.id)) == 8
    postgres.dispose()
    assert sqlite_file.read_bytes() == original
