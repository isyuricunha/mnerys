"""Owner-scoped agent profile configuration, separate from execution authority."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Mapping

from core.atomic_io import atomic_write_json, store_transaction

CONTEXT_NAMES = frozenset({"SOUL.md", "USER.md", "MEMORY.md", "AGENTS.md"})
_MAX_PROFILES = 32
_MAX_DOCUMENT_CHARS = 16_000
PROFILE_ID_PATTERN = r"^[a-z0-9][a-z0-9-]{0,63}$"
_PROFILE_ID = re.compile(PROFILE_ID_PATTERN)


class ProfileConflict(ValueError):
    """An owner-scoped write could not be applied to the current state."""


class ProfileNotFound(LookupError):
    """The requested profile does not exist for this owner."""


class AgentProfileStore:
    def __init__(self, data_root):
        self.root = Path(data_root) / "agent-profiles"

    def _path(self, owner: str) -> Path:
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError("Agent profiles require an explicit owner")
        return self.root / (hashlib.sha256(owner.encode("utf-8")).hexdigest() + ".json")

    def _read(self, path: Path) -> dict:
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"version": 1, "profiles": {}, "default_profile_id": None}
        if not isinstance(state, dict) or state.get("version") != 1 or not isinstance(state.get("profiles"), dict):
            raise ValueError("Invalid agent profile store")
        return state

    def list(self, owner: str) -> dict:
        state = self._read(self._path(owner))
        return {
            "default_profile_id": state["default_profile_id"],
            "profiles": [
                {"id": row["id"], "name": row["name"]}
                for _, row in sorted(state["profiles"].items())
            ],
        }

    def get(self, owner: str, profile_id: str) -> dict | None:
        return self._read(self._path(owner))["profiles"].get(profile_id)

    def select(self, owner: str, profile_id: str | None = None) -> dict | None:
        """Read the selected profile and default pointer from the same snapshot."""
        state = self._read(self._path(owner))
        selected = profile_id if profile_id is not None else state["default_profile_id"]
        return state["profiles"].get(selected) if selected is not None else None

    def set_default(self, owner: str, profile_id: str | None, *, expected_profile_id: str | None) -> dict:
        path = self._path(owner)

        @store_transaction(lambda: str(path))
        def save():
            state = self._read(path)
            previous = state["default_profile_id"]
            if previous != expected_profile_id:
                raise ProfileConflict("Default profile changed; reload before saving")
            if profile_id is not None and profile_id not in state["profiles"]:
                raise ProfileNotFound("Agent profile not found")
            if previous != profile_id:
                state["default_profile_id"] = profile_id
                atomic_write_json(str(path), state, indent=2)
            return {"default_profile_id": profile_id}

        return save()

    def put(
        self, owner: str, profile_id: str, name: str, documents: Mapping[str, str],
        *, make_default: bool = False, expected_revision: str | None = None,
    ) -> dict:
        name = name.strip()
        if not _PROFILE_ID.fullmatch(profile_id) or not 1 <= len(name) <= 120:
            raise ValueError("Invalid agent profile identifier or name")
        if not isinstance(documents, Mapping) or set(documents) - CONTEXT_NAMES or any(
            not isinstance(text, str) or len(text) > _MAX_DOCUMENT_CHARS for text in documents.values()
        ):
            raise ValueError("Invalid agent profile context documents")
        path = self._path(owner)

        @store_transaction(lambda: str(path))
        def save():
            state = self._read(path)
            current = state["profiles"].get(profile_id)
            if current is None and len(state["profiles"]) >= _MAX_PROFILES:
                raise ProfileConflict("Agent profile limit reached")
            if (current or {}).get("revision") != expected_revision:
                raise ProfileConflict("Agent profile changed; reload before saving")
            row = {"id": profile_id, "name": name, "documents": dict(documents)}
            row["revision"] = hashlib.sha256(
                json.dumps(row, sort_keys=True, ensure_ascii=False).encode("utf-8"),
            ).hexdigest()
            state["profiles"][profile_id] = row
            if make_default:
                state["default_profile_id"] = profile_id
            atomic_write_json(str(path), state, indent=2)
            return row

        return save()


def default_store() -> AgentProfileStore:
    from src.constants import DATA_DIR

    return AgentProfileStore(DATA_DIR)
