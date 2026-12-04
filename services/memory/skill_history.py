"""Bounded, private SKILL.md revision history."""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

from core.atomic_io import atomic_write_json

HISTORY_NAME = ".mnerys-revisions.json"
MAX_REVISIONS = 20


def revision_id(markdown: str) -> str:
    return hashlib.sha256(markdown.encode("utf-8")).hexdigest()


def read(skill_path: str) -> list[dict]:
    path = Path(skill_path).with_name(HISTORY_NAME)
    if path.is_symlink():
        raise ValueError("Invalid skill revision history path")
    try:
        with path.open(encoding="utf-8") as handle:
            rows = json.load(handle)
    except FileNotFoundError:
        return []
    if not isinstance(rows, list) or len(rows) > MAX_REVISIONS:
        raise ValueError("Invalid skill revision history")
    for row in rows:
        if (
            not isinstance(row, dict) or not isinstance(row.get("markdown"), str)
            or row.get("id") != revision_id(row["markdown"])
            or type(row.get("at")) is not int or row["at"] < 0
            or not isinstance(row.get("version"), str)
        ):
            raise ValueError("Invalid skill revision entry")
    return rows


def remember(skill_path: str, markdown: str, version: str) -> None:
    path = Path(skill_path).with_name(HISTORY_NAME)
    rows = read(skill_path)
    identifier = revision_id(markdown)
    rows = [row for row in rows if row["id"] != identifier]
    rows.insert(0, {"id": identifier, "at": int(time.time()),
                    "version": version, "markdown": markdown})
    atomic_write_json(str(path), rows[:MAX_REVISIONS])


class RevisionConflict(ValueError):
    """The caller previewed an earlier current revision."""
