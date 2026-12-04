"""Owner-scoped agent profile configuration, separate from execution authority."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
from typing import Callable, Mapping

from core.atomic_io import atomic_write_json, store_transaction

CONTEXT_NAMES = frozenset({"SOUL.md", "USER.md", "MEMORY.md", "AGENTS.md"})
_MAX_PROFILES = 32
_MAX_DOCUMENT_CHARS = 16_000
MAX_MEMORY_RETENTION_DAYS = 3650
PROFILE_ID_PATTERN = r"^[a-z0-9][a-z0-9-]{0,63}$"
_PROFILE_ID = re.compile(PROFILE_ID_PATTERN)


class ProfileConflict(ValueError):
    """An owner-scoped write could not be applied to the current state."""


class ProfileNotFound(LookupError):
    """The requested profile or memory does not exist for this owner."""


def public_profile(row: dict) -> dict:
    """Expose settings, never the internal memory-bank identity."""
    return {key: value for key, value in row.items() if key != "_memory_bank"}


class AgentProfileStore:
    def __init__(self, data_root):
        self.root = Path(data_root) / "agent-profiles"

    def _path(self, owner: str) -> Path:
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError("Agent profiles require an explicit owner")
        return self.root / (hashlib.sha256(owner.encode("utf-8")).hexdigest() + ".json")

    def _prepare_directory(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.name == "posix" and self.root.stat().st_mode & 0o077:
            # Existing installations might have been created with their
            # process umask rather than a private application directory.
            self.root.chmod(0o700)

    def _memory_directory(self, owner: str, bank_id: str) -> Path:
        if not isinstance(bank_id, str) or not re.fullmatch(r"[0-9a-f]{32}", bank_id):
            raise ValueError("Invalid profile memory bank")
        return self.root.parent / "agent-profile-memory" / self._path(owner).stem / bank_id

    def with_memory_state(
        self, owner: str, profile_id: str, action: Callable, *, expected_revision: str | None = None,
    ):
        """Serialize bank access with profile changes, consent and deletion."""
        path = self._path(owner)
        self._prepare_directory()

        @store_transaction(lambda: str(path))
        def run():
            row = self._read(path)["profiles"].get(profile_id)
            if row is None:
                raise ProfileNotFound("Agent profile not found")
            if expected_revision is not None and row["revision"] != expected_revision:
                raise ProfileConflict("Agent profile changed; reload before saving")
            bank = row.get("_memory_bank")
            directory = self._memory_directory(owner, bank) if bank is not None else None
            return action(directory, bool(row.get("memory_enabled")), row.get("memory_max_age_days"))

        return run()

    def _edit_memory_settings(
        self, owner: str, profile_id: str, expected_revision: str, edit: Callable,
    ) -> dict:
        path = self._path(owner)
        self._prepare_directory()

        @store_transaction(lambda: str(path))
        def save():
            state = self._read(path)
            row = state["profiles"].get(profile_id)
            if row is None:
                raise ProfileNotFound("Agent profile not found")
            if row["revision"] != expected_revision:
                raise ProfileConflict("Agent profile changed; reload before saving")
            if edit(row):
                row["revision"] = secrets.token_hex(32)
                atomic_write_json(str(path), state, indent=2)
            return public_profile(row)

        return save()

    def set_memory_enabled(
        self, owner: str, profile_id: str, *, enabled: bool, expected_revision: str,
    ) -> dict:
        def edit(row):
            if bool(row.get("memory_enabled")) == enabled:
                return False
            if enabled and "_memory_bank" not in row:
                row["_memory_bank"] = secrets.token_hex(16)
            row["memory_enabled"] = enabled
            return True

        return self._edit_memory_settings(owner, profile_id, expected_revision, edit)

    def set_memory_retention(
        self, owner: str, profile_id: str, *, max_age_days: int | None, expected_revision: str,
    ) -> dict:
        if max_age_days is not None and (
            type(max_age_days) is not int or not 1 <= max_age_days <= MAX_MEMORY_RETENTION_DAYS
        ):
            raise ValueError("Invalid private profile memory retention")

        def edit(row):
            previous = row.get("memory_max_age_days")
            if previous == max_age_days:
                return False
            if previous is not None and row.get("_memory_bank") is not None:
                # Don't revive expired items by loosening or clearing a
                # policy before that bank has been accessed again.
                from src.profile_memory import purge_expired_profile_memory

                purge_expired_profile_memory(
                    self._memory_directory(owner, row["_memory_bank"]), owner, previous,
                )
            if max_age_days is None:
                row.pop("memory_max_age_days", None)
            else:
                row["memory_max_age_days"] = max_age_days
            return True

        return self._edit_memory_settings(owner, profile_id, expected_revision, edit)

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
        self._prepare_directory()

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

    def delete(self, owner: str, profile_id: str, *, expected_revision: str) -> None:
        path = self._path(owner)
        self._prepare_directory()

        @store_transaction(lambda: str(path))
        def remove():
            state = self._read(path)
            row = state["profiles"].get(profile_id)
            if row is None:
                raise ProfileNotFound("Agent profile not found")
            if row["revision"] != expected_revision:
                raise ProfileConflict("Agent profile changed; reload before deleting")
            bank = row.get("_memory_bank")
            if bank is not None:
                # Require explicit forgetting first: a profile deletion must
                # never leave private memories detached from their owner UI.
                from src.profile_memory import read_profile_memory

                if read_profile_memory(self._memory_directory(owner, bank), owner):
                    raise ProfileConflict("Forget this profile's saved memories before deleting it")
            del state["profiles"][profile_id]
            if state["default_profile_id"] == profile_id:
                state["default_profile_id"] = None
            atomic_write_json(str(path), state, indent=2)

        remove()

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
        self._prepare_directory()

        @store_transaction(lambda: str(path))
        def save():
            state = self._read(path)
            current = state["profiles"].get(profile_id)
            if current is None and len(state["profiles"]) >= _MAX_PROFILES:
                raise ProfileConflict("Agent profile limit reached")
            if (current or {}).get("revision") != expected_revision:
                raise ProfileConflict("Agent profile changed; reload before saving")
            row = {"id": profile_id, "name": name, "documents": dict(documents)}
            if current is not None and "_memory_bank" in current:
                row["_memory_bank"] = current["_memory_bank"]
                row["memory_enabled"] = bool(current.get("memory_enabled"))
            if current is not None and "memory_max_age_days" in current:
                row["memory_max_age_days"] = current["memory_max_age_days"]
            # An opaque revision identifies this write, not just its text.
            # An old delete/edit must not apply to a recreated identical row.
            row["revision"] = secrets.token_hex(32)
            state["profiles"][profile_id] = row
            if make_default:
                state["default_profile_id"] = profile_id
            atomic_write_json(str(path), state, indent=2)
            return row

        return save()


def default_store() -> AgentProfileStore:
    from src.constants import DATA_DIR

    return AgentProfileStore(DATA_DIR)
