"""Bounded, owner-scoped search over displayable saved chat messages."""

import re

from sqlalchemy import case, func, or_, select
from sqlalchemy.exc import SQLAlchemyError

from core import database
from core.database import ChatMessage, Session
from src.gateway_session_export import visible_transcript_text
from src.gateway_session_store import SessionStoreError, is_hidden_session_name
from src.saved_history_visibility import displayable_history_metadata
from src.request_models import LEGACY_SEARCH_LIMIT_MAX, SAVED_SEARCH_QUERY_MAX


_CANDIDATE_LIMIT = 400
_MAX_SOURCE_CHARS = 128 * 1024
_MAX_META_CHARS = 16 * 1024
_ROLES = ("user", "assistant")
_INLINE_MEDIA = re.compile(r"data:(?:image|audio|video)/", re.IGNORECASE)
_SYSTEM_FOLDERS = {"Assistant", "Tasks"}


def search_saved_messages(
    query: str, *, owner: str | None, limit: int = 20, local_single_user: bool = False, archived: bool = False,
) -> dict:
    """Match literal text in the same displayable transcript used for export.

    SQL primes a bounded candidate list; only normalized visible text can
    produce a hit or a snippet. A limit is not reported as an exhaustive miss.
    No neighboring messages, raw content or metadata leave this projection.
    """
    if not owner and (archived or not local_single_user):
        raise SessionStoreError("Gateway search requires an authenticated owner", status_code=401)
    if not isinstance(query, str) or len(query) > SAVED_SEARCH_QUERY_MAX or any(not c.isprintable() for c in query):
        raise SessionStoreError("Use a printable search phrase of at most 160 characters", status_code=422)
    if type(limit) is not int or not 1 <= limit <= LEGACY_SEARCH_LIMIT_MAX:
        raise SessionStoreError("Search limit must be 1–100", status_code=422)
    scope_receipt = {"archived": True} if archived else {}
    query = query.strip()
    if not query:
        return {"results": [], "partial": False, **scope_receipt}

    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    pattern = re.compile(re.escape(query), re.IGNORECASE)
    size = func.length(ChatMessage.content)
    sql = select(
        ChatMessage.id, ChatMessage.session_id, ChatMessage.role,
        case((size <= _MAX_SOURCE_CHARS, ChatMessage.content), else_=None).label("content"),
        ChatMessage.meta_data, ChatMessage.timestamp, Session.name, Session.folder,
    ).join(Session, ChatMessage.session_id == Session.id).where(
        Session.archived.is_(archived),
        ChatMessage.role.in_(_ROLES),
        func.coalesce(func.length(ChatMessage.meta_data), 0) <= _MAX_META_CHARS,
    )
    if query.isascii():
        # Serialized blocks may contain escapes or display placeholders.
        sql = sql.where(or_(
            ChatMessage.content.ilike("%" + escaped + "%", escape="\\"),
            func.ltrim(ChatMessage.content).like("[%"),
        ))
    # Unicode case-insensitive matching in SQLite is otherwise ASCII-only.
    # Use the same bounded Python text comparison on both backends.
    if owner:
        sql = sql.where(Session.owner == owner)
    sql = sql.order_by(ChatMessage.timestamp.is_(None), ChatMessage.timestamp.desc(), ChatMessage.id).limit(
        _CANDIDATE_LIMIT + 1
    ).execution_options(yield_per=8)

    hits = []
    skipped_large = False
    try:
        with database.SessionLocal() as db:
            for examined, row in enumerate(db.execute(sql)):
                if examined >= _CANDIDATE_LIMIT:
                    return {"results": hits, "partial": True, **scope_receipt}
                if (is_hidden_session_name(row.name) or (row.name or "").startswith("[CMP] ")
                        or row.folder in _SYSTEM_FOLDERS or displayable_history_metadata(row.meta_data) is None):
                    continue
                if row.content is None:
                    skipped_large = True
                    continue
                try:
                    visible = visible_transcript_text(row.content)
                except SessionStoreError:
                    # One unreadable message never contributes a match.
                    continue
                # Legacy malformed blocks sometimes leave embedded media in
                # the display string. Do not index or emit any of that row.
                if visible is None or _INLINE_MEDIA.search(visible):
                    continue
                match = pattern.search(visible)
                if match is None:
                    continue
                if len(hits) == limit:
                    return {"results": hits, "partial": True, **scope_receipt}
                start, end = max(0, match.start() - 60), min(len(visible), match.end() + 60)
                snippet = ("…" if start else "") + visible[start:end] + ("…" if end < len(visible) else "")
                hits.append({
                    "message_id": row.id,
                    "session_id": row.session_id,
                    "session_name": (row.name or "Untitled")[:200],
                    "role": row.role,
                    "content_snippet": snippet,
                    "timestamp": row.timestamp.isoformat() if row.timestamp is not None else None,
                })
    except SQLAlchemyError as error:
        raise SessionStoreError("Saved conversation search is temporarily unavailable", status_code=503) from error
    return {"results": hits, "partial": skipped_large, **scope_receipt}
