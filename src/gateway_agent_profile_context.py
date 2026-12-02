"""Resolve private context only for an owner-admitted ordinary turn."""
from dataclasses import dataclass, field
from typing import Any

from src.agent_profiles import CONTEXT_NAMES, default_store
from src.gateway_admission import AdmittedSession, AdmissionDenied
from src.gateway_context_admission import owner_for_admitted_context
from src.prompt_security import untrusted_context_message


@dataclass(frozen=True)
class AdmittedProfileContext:
    # A snapshot for this one turn; not a persisted session setting or a grant.
    admission: AdmittedSession = field(repr=False)
    documents: tuple[tuple[str, str], ...] = field(repr=False)

    def model_messages(self, admission: AdmittedSession) -> list[dict]:
        if self.admission is not admission or admission.principal.delegated:
            raise AdmissionDenied(403, "Profile context does not match the admitted turn")
        result = []
        for name, content in self.documents:
            message = untrusted_context_message(f"owner-selected agent profile: {name}", content)
            message["metadata"]["exclude_from_compaction_summary"] = True
            result.append(message)
        return result


def load_admitted_profile_context(
    admission: AdmittedSession,
    session: Any,
    session_id: str,
    *,
    profile_id: str | None = None,
    use_default: bool = True,
    restricted_turn: bool = False,
) -> AdmittedProfileContext | None:
    owner = owner_for_admitted_context(admission, session, session_id)
    if not owner or admission.principal.delegated or restricted_turn or getattr(session, "incognito", False):
        if profile_id is not None:
            raise AdmissionDenied(403, "Private profile context is not available for this turn")
        return None
    if profile_id is None and not use_default:
        return None
    try:
        row = default_store().select(owner, profile_id)
    except (OSError, ValueError) as exc:
        raise AdmissionDenied(503, "Private profile context is unavailable") from exc
    if row is None:
        if profile_id is not None:
            raise AdmissionDenied(404, "Agent profile not found")
        return None
    data = row.get("documents") if isinstance(row, dict) else None
    if not isinstance(data, dict) or any(not isinstance(text, str) for text in data.values()):
        raise AdmissionDenied(503, "Private profile context is unavailable")
    documents = tuple((name, data[name]) for name in sorted(CONTEXT_NAMES & data.keys()) if data[name].strip())
    return AdmittedProfileContext(admission, documents) if documents else None
