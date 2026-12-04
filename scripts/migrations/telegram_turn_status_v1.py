#!/usr/bin/env python3
"""Explicitly add the nullable Telegram-origin message ID and lookup index."""
from __future__ import annotations

import argparse
import os
from pathlib import Path

from sqlalchemy import BigInteger, create_engine, inspect
from sqlalchemy.engine import make_url

_TABLE = "telegram_reply_targets"
_COLUMN = "inbound_message_id"
_INDEX = "ix_telegram_reply_targets_inbound"
_KEYS = ("bot_id", "chat_id", "link_id", _COLUMN)


def _existing_parts(conn) -> tuple[bool, bool]:
    schema = inspect(conn)
    if conn.dialect.name not in {"sqlite", "postgresql"} or not schema.has_table(_TABLE):
        raise ValueError("The existing Telegram reply-target table is required")
    columns = {row["name"]: row for row in schema.get_columns(_TABLE)}
    if not {"turn_id", "bot_id", "chat_id", "link_id", "update_id", "message_date", "delivery_status"} <= columns.keys():
        raise ValueError("The existing Telegram reply-target schema is incomplete")
    column = columns.get(_COLUMN)
    index = next((row for row in schema.get_indexes(_TABLE) if row["name"] == _INDEX), None)
    if column is not None and (not column["nullable"] or not isinstance(column["type"], BigInteger)):
        raise ValueError("The existing inbound message-ID column does not match the contract")
    if index is not None and (tuple(index["column_names"]) != _KEYS or index["unique"]):
        raise ValueError("The existing inbound message-ID index does not match the contract")
    return column is not None, index is not None


def inspect_or_install(engine, *, apply: bool = False) -> str:
    """Add only nullable storage and its index; never infer or backfill IDs."""
    with engine.begin() as conn:
        if apply and conn.dialect.name == "sqlite":
            conn.exec_driver_sql("BEGIN IMMEDIATE")  # Ensure SQLite DDL is transactional.
        if apply and conn.dialect.name == "postgresql":
            # Fail promptly instead of backing up application traffic.
            conn.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
        column, index = _existing_parts(conn)
        if column and index:
            return "already_installed"
        if not apply:
            return "missing"
        if not column:
            conn.exec_driver_sql(f"ALTER TABLE {_TABLE} ADD COLUMN {_COLUMN} BIGINT")
        if not index:
            conn.exec_driver_sql(f"CREATE INDEX {_INDEX} ON {_TABLE} ({', '.join(_KEYS)})")
        if _existing_parts(conn) != (True, True):
            raise ValueError("The installed Telegram status schema did not verify")
        return "installed"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Check only (default)")
    mode.add_argument("--apply", action="store_true", help="Apply the additive migration")
    parser.add_argument("--verified-backup", action="store_true")
    args = parser.parse_args()
    url = os.environ.get("DATABASE_URL")
    if not url:
        print("Refusing migration: explicit DATABASE_URL required")
        return 3
    if args.apply and (not args.verified_backup or os.environ.get("MNERYS_TELEGRAM_TURN_STATUS_MIGRATION_APPROVED") != "1"):
        print("Refusing migration: verified backup and explicit approval required")
        return 3
    engine = None
    try:
        target = make_url(url)
        if target.get_backend_name() == "sqlite" and (
            not target.database or not Path(target.database).is_file()
        ):
            print("Refusing migration: an existing SQLite file is required")
            return 3
        # Do not import the application's engine: it can initialize schema on
        # import and undermine the read-only semantics of --check.
        engine = create_engine(target)
        state = inspect_or_install(engine, apply=args.apply)
    except Exception:
        print("Telegram turn-status schema verification or migration failed")
        return 2
    finally:
        if engine is not None:
            engine.dispose()
    print("Telegram turn-status schema:", state)
    return 0 if state != "missing" else 3


if __name__ == "__main__":
    raise SystemExit(main())
