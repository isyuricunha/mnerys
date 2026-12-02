"""Explicit local memory for a private profile; separate from persona documents."""
from __future__ import annotations

from pathlib import Path
import re

from core.atomic_io import atomic_write_json
from src.agent_profiles import AgentProfileStore, ProfileConflict, ProfileNotFound
from src.memory import MemoryManager, MemoryStoreUnreadable, get_text_similarity

PROFILE_MEMORY_FORMAT = "mnerys-profile-memory-v1"
MAX_PROFILE_MEMORIES = 512
MAX_PROFILE_MEMORY_CHARS = 5000
PROFILE_MEMORY_CATEGORY = r"^(fact|preference|identity|project|context)$"


def read_profile_memory(directory: Path | None, owner: str) -> list[dict]:
    if directory is None:
        return []
    rows = MemoryManager(str(directory), create=False).load_all_for_update()
    if any(row.get("owner") != owner for row in rows):
        raise MemoryStoreUnreadable("Profile memory owner mismatch")
    return rows


def _public_memory(row: dict) -> dict:
    return {key: row[key] for key in ("id", "text", "category", "timestamp")}


def _write_profile_memory(directory: Path, rows: list[dict]) -> None:
    # Reuse the canonical local memory filename but keep unrelated account
    # state out of this bank. The caller holds the profile transaction lock.
    for private_dir in (directory.parent.parent, directory.parent, directory):
        private_dir.mkdir(exist_ok=True, mode=0o700)
    canonical = MemoryManager(str(directory), create=False)
    atomic_write_json(canonical.memory_file, rows, indent=2)


class ProfileMemoryStore:
    def __init__(self, profiles: AgentProfileStore):
        self.profiles = profiles

    def export(self, owner: str, profile_id: str) -> dict:
        def collect(directory, enabled):
            return {
                "format": PROFILE_MEMORY_FORMAT, "profile_id": profile_id,
                "enabled": enabled,
                "memories": [_public_memory(row) for row in read_profile_memory(directory, owner)],
            }

        return self.profiles.with_memory_state(owner, profile_id, collect)

    def recall(self, owner: str, profile_id: str, query: str, *, expected_revision: str) -> tuple[str, ...]:
        """Read relevant local facts only from the admitted profile's current bank."""
        query = query.strip()[:5000]
        if not query:
            return ()

        def select(directory, enabled):
            if not enabled or directory is None:
                return ()
            scored = [
                (get_text_similarity(query, row["text"]), row["timestamp"], row["id"], row["text"])
                for row in read_profile_memory(directory, owner)
            ]
            relevant = [row[-1][:1000] for row in sorted(scored, reverse=True) if row[0] >= 0.12]
            return tuple(relevant[:4])

        try:
            return self.profiles.with_memory_state(owner, profile_id, select, expected_revision=expected_revision)
        except (ProfileConflict, ProfileNotFound):
            # Consent/profile changed after admission. Don't read a new bank
            # or fall back to account-wide memories.
            return ()

    def remember(
        self, owner: str, profile_id: str, *, text: str, category: str, expected_revision: str,
    ) -> dict:
        text = text.strip()
        if not 1 <= len(text) <= MAX_PROFILE_MEMORY_CHARS or not re.fullmatch(PROFILE_MEMORY_CATEGORY, category):
            raise ValueError("Invalid profile memory")

        def add(directory, enabled):
            if not enabled or directory is None:
                raise ProfileConflict("Enable local memory for this profile before adding memories")
            rows = read_profile_memory(directory, owner)
            if len(rows) >= MAX_PROFILE_MEMORIES:
                raise ProfileConflict("Profile memory limit reached")
            canonical = MemoryManager(str(directory), create=False)
            row = canonical.add_entry(text, source="user", category=category, owner=owner)
            _write_profile_memory(directory, rows + [row])
            return _public_memory(row)

        return self.profiles.with_memory_state(owner, profile_id, add, expected_revision=expected_revision)

    def restore(
        self, owner: str, profile_id: str, imported: list[dict], *, expected_revision: str,
    ) -> dict:
        """Restore exact exported records without overwriting existing memories."""
        def merge(directory, enabled):
            if not enabled or directory is None:
                raise ProfileConflict("Enable local memory for this profile before restoring memories")
            existing = read_profile_memory(directory, owner)
            known = {row["id"]: _public_memory(row) for row in existing}
            appended = []
            for row in imported:
                prior = known.get(row["id"])
                if prior is not None:
                    if prior != row:
                        raise ProfileConflict("A memory ID has different contents; nothing was restored")
                    continue
                appended.append({**row, "owner": owner, "source": "import", "uses": 0})
                known[row["id"]] = row
            if len(known) > MAX_PROFILE_MEMORIES:
                raise ProfileConflict("Profile memory limit reached; nothing was restored")
            if appended:
                _write_profile_memory(directory, existing + appended)
            return {"added": len(appended), "unchanged": len(imported) - len(appended)}

        return self.profiles.with_memory_state(owner, profile_id, merge, expected_revision=expected_revision)

    def forget(
        self, owner: str, profile_id: str, memory_id: str, *, expected_revision: str | None = None,
    ) -> None:
        def remove(directory, _enabled):
            rows = read_profile_memory(directory, owner)
            kept = [row for row in rows if row["id"] != memory_id]
            if directory is None or len(kept) == len(rows):
                raise ProfileNotFound("Profile memory not found")
            memory_file = Path(MemoryManager(str(directory), create=False).memory_file)
            if kept:
                atomic_write_json(str(memory_file), kept, indent=2)
            else:
                memory_file.unlink()
                directory.rmdir()

        self.profiles.with_memory_state(owner, profile_id, remove, expected_revision=expected_revision)
