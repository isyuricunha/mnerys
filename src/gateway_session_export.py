"""A read-only, owner-scoped export of the saved, user-visible transcript."""

from datetime import datetime, timezone
import json

from sqlalchemy import and_

from core import database
from core.database import ChatMessage, Session
from src.gateway_session_store import SessionStoreError, is_hidden_session_name

_EXPORT_ROLES = ("user", "assistant")
_BLOCK_TYPES = {"text", "image_url", "input_image", "audio", "input_audio"}
_MAX_EXPORT_BYTES = 16 * 1024 * 1024
_MAX_SOURCE_CHARS = 8 * 1024 * 1024


def _public_metadata(meta) -> bool:
    if not meta:
        return True
    try:
        attributes = json.loads(meta)
    except (TypeError, ValueError, RecursionError):
        return False
    return isinstance(attributes, dict) and not attributes.get("hidden")


def _visible_content(raw) -> str | None:
    from routes.chat_helpers import strip_tui_local_context
    from routes.history.history_routes import _history_display_content

    if not isinstance(raw, str):
        return None
    content = raw
    if raw.lstrip().startswith("["):
        try:
            blocks = json.loads(raw)
        except (ValueError, TypeError, RecursionError):
            blocks = None
        if (
            isinstance(blocks, list) and blocks
            and all(isinstance(part, dict) and isinstance(part.get("type"), str) for part in blocks)
            and any(part["type"] in _BLOCK_TYPES for part in blocks)
        ):
            content = blocks
    try:
        content = strip_tui_local_context(_history_display_content(content))
    except RecursionError:
        raise SessionStoreError("The saved conversation contains an unreadable message", status_code=422) from None
    return content if isinstance(content, str) and content else None


def read_session_export(session_id: str, *, owner: str | None, local_single_user: bool = False) -> dict:
    """Read one transcript snapshot, without hydrating cache or mutating the session.

    Only callers already admitted to the no-auth single-user surface may
    opt out of owner filtering. All authenticated surfaces require an owner.
    """
    if not owner and not local_single_user:
        raise SessionStoreError("Conversation not found", status_code=404)
    from sqlalchemy import case, func

    size = func.length(ChatMessage.content)
    with database.SessionLocal() as db:
        query = db.query(
            Session.name, Session.model, ChatMessage.role, ChatMessage.meta_data,
            case((size <= _MAX_SOURCE_CHARS, ChatMessage.content), else_=None).label("content"),
            size.label("content_length"),
        ).select_from(Session).outerjoin(ChatMessage, and_(
            ChatMessage.session_id == Session.id, ChatMessage.role.in_(_EXPORT_ROLES),
        )).filter(Session.id == session_id)
        if owner:
            query = query.filter(Session.owner == owner)
        rows = query.order_by(ChatMessage.timestamp, ChatMessage.id).yield_per(4)
        export = None
        budget = 0
        for row in rows:
            if export is None:
                if is_hidden_session_name(row.name) or (row.name or "").startswith("[CMP] "):
                    raise SessionStoreError("Conversation not found", status_code=404)
                export = {
                    "name": row.name or "", "model": row.model or "",
                    "exported": datetime.now(timezone.utc).isoformat(), "messages": [],
                }
                budget = len(json.dumps(export, ensure_ascii=True))
                if budget > _MAX_EXPORT_BYTES:
                    raise SessionStoreError("The saved conversation is too large to export", status_code=413)
            if row.role is None or not _public_metadata(row.meta_data):
                continue
            if row.content_length is not None and row.content_length > _MAX_SOURCE_CHARS:
                raise SessionStoreError("The saved conversation is too large to export", status_code=413)
            content = _visible_content(row.content)
            if content is None:
                continue
            item = {"role": row.role, "content": content}
            budget += len(json.dumps(item, ensure_ascii=True)) + 2
            if budget > _MAX_EXPORT_BYTES:
                raise SessionStoreError("The saved conversation is too large to export", status_code=413)
            export["messages"].append(item)

        if export is None:
            raise SessionStoreError("Conversation not found", status_code=404)
        return export
