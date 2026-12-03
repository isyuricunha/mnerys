"""Visibility checks for already-persisted conversation display rows."""

import json


def displayable_history_metadata(raw) -> dict | None:
    """Return metadata only for displayable rows, treating unreadable rows as private."""
    if raw is None or raw == "":
        return {}
    try:
        value = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(value, dict) or value.get("hidden"):
        return None
    return value
