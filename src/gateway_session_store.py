"""Owner-scoped session storage for the Gateway v1 routes (M4.1).

The router stays a transport/admission surface and never touches the
database; every read and write here goes through the configured SQLAlchemy
session factory and keeps rows owner-scoped. Session creation and model
hints are validated server-side against the registered endpoints: raw
endpoint URLs and API keys are never accepted on this surface.
"""

from collections.abc import Iterable
from contextlib import contextmanager
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from src.gateway_admission import AdmittedSession, AdmissionDenied, require_admitted_session
from src.saved_history_visibility import displayable_history_metadata

from core import database as core_database
from core.database import (
    ChatMessage as DbChatMessage,
    ModelEndpoint,
    Session as DbSession,
    utcnow_naive,
)

HIDDEN_SYSTEM_SESSION_NAMES = {
    "[Task] Chat Sessions Tidy",
    "[Task] Documents Tidy",
    "[Task] Memory Tidy",
    "[Task] Research Tidy",
    "[Task] Email Mark Boundaries",
    "[Task] Email Tags",
    "[Task] Skills Audit",
}


class SessionStoreError(RuntimeError):
    """A store rule rejected the operation; ``status_code`` maps to HTTP."""

    def __init__(self, message: str, *, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def is_hidden_session_name(name: str | None) -> bool:
    """Return whether a session should be omitted from client listings."""
    clean = (name or "").strip()
    return (
        clean in ("Nobody", "Incognito")
        or clean in HIDDEN_SYSTEM_SESSION_NAMES
        or clean.startswith("SFT trace batch ")
    )


def _db():
    """Open one session from the configured application factory."""
    return core_database.SessionLocal()


@contextmanager
def passive_session_read(unavailable_message: str):
    """Fail owner-scoped database reads as unavailable, not empty or missing."""
    try:
        with _db() as db:
            yield db
    except SQLAlchemyError as exc:
        raise SessionStoreError(unavailable_message, status_code=503) from exc


def durable_session_ownership(session_id: str):
    """Look up only the stored owner; never hydrate or touch the session."""
    from src.session_repository import SqlSessionOwnershipLookup

    try:
        return SqlSessionOwnershipLookup(_db, DbSession)(session_id)
    except SQLAlchemyError as exc:
        raise SessionStoreError("Conversation ownership is temporarily unavailable", status_code=503) from exc


def list_owner_sessions(owner: str, *, archived: bool = False) -> list[dict]:
    """Return durable active or archived, explicitly owned conversation metadata."""
    statement = (
        select(DbSession.id, DbSession.name, DbSession.model, DbSession.mode)
        .where(DbSession.owner == owner, DbSession.archived.is_(archived))
        .order_by(DbSession.is_important.desc(), DbSession.updated_at.desc())
    )
    try:
        with _db() as db:
            return [
                {"id": row.id, "name": row.name, "model": row.model, "mode": row.mode or "chat"}
                for row in db.execute(statement)
                if not is_hidden_session_name(row.name)
            ]
    except SQLAlchemyError as exc:
        raise SessionStoreError(
            "The saved conversation list is temporarily unavailable", status_code=503,
        ) from exc


def _read_session_metadata(db, session_id: str, owner: str):
    parent = db.query(
        DbSession.id, DbSession.name, DbSession.model, DbSession.mode, DbSession.cwd, DbSession.endpoint_id,
        DbSession.yolo_enabled, DbSession.reasoning_effort, DbSession.revision, DbSession.incarnation_id,
        DbSession.archived,
    ).filter(DbSession.id == session_id, DbSession.owner == owner).first()
    if parent is None:
        raise SessionStoreError("Session not found", status_code=404)
    return parent


def _public_session_metadata(parent) -> dict:
    return {
        "id": parent.id, "name": parent.name, "model": parent.model,
        "mode": parent.mode or "chat", "cwd": parent.cwd, "endpoint_id": parent.endpoint_id,
        "yolo_enabled": bool(parent.yolo_enabled), "reasoning_effort": parent.reasoning_effort,
        "revision": parent.revision,
    }


def archived_conversation_link(session_id: str, *, owner: str) -> dict:
    """Confirm an explicitly owned archive eligible for a user-facing link."""
    try:
        with _db() as db:
            row = db.execute(select(DbSession.id, DbSession.name, DbSession.folder).where(
                DbSession.id == session_id, DbSession.owner == owner, DbSession.archived.is_(True),
            )).one_or_none()
    except SQLAlchemyError as exc:
        raise SessionStoreError("Archive lookup is temporarily unavailable", status_code=503) from exc
    if (row is None or row.id == "openclaw" or is_hidden_session_name(row.name)
            or row.folder in {"Assistant", "Tasks"}):
        raise SessionStoreError("Conversation not found", status_code=404)
    return {"id": row.id, "archived": True}


def read_session_settings(session_id: str, *, owner: str) -> dict:
    """Metadata-only lookup; never hydrate or touch the conversation."""
    with passive_session_read("Conversation settings are temporarily unavailable") as db:
        parent = _read_session_metadata(db, session_id, owner)
        return {**_public_session_metadata(parent), "archived": parent.archived is True}


def read_session_limits_route(session_id: str, *, owner: str | None, incarnation_id: str | None):
    """Private, immutable projection of the exact route to pass to the probe."""
    try:
        with _db() as db:
            row = db.execute(select(
                DbSession.model, DbSession.endpoint_id, DbSession.endpoint_url,
                DbSession.max_tokens_override, DbSession.revision,
            ).where(
                DbSession.id == session_id, DbSession.owner == owner,
                DbSession.incarnation_id == incarnation_id,
            )).one_or_none()
    except SQLAlchemyError as exc:
        raise SessionStoreError("Conversation limits are temporarily unavailable", status_code=503) from exc
    if row is None:
        raise SessionStoreError("Session not found", status_code=404)
    return row


def session_history_page(
    session_id: str, *, owner: str, limit: int, offset: int,
) -> dict:
    """One persisted, sanitized history page for an owner-checked session."""
    from routes.chat_helpers import strip_tui_local_context
    from routes.history.history_routes import _history_display_content

    with passive_session_read("The saved conversation history is temporarily unavailable") as db:
        parent = _read_session_metadata(db, session_id, owner)
        from sqlalchemy import exists
        current_parent = exists().where(
            DbSession.id == DbChatMessage.session_id, DbSession.owner == owner,
            DbSession.incarnation_id == parent.incarnation_id,
        )
        messages = db.query(DbChatMessage).filter(DbChatMessage.session_id == session_id, current_parent)
        total = messages.count()
        page_limit = max(1, min(int(limit), 500))
        page_offset = max(0, min(int(offset), total))
        rows = (
            messages.order_by(DbChatMessage.timestamp, DbChatMessage.id)
            .offset(page_offset)
            .limit(page_limit)
            .all()
        )
        history = []
        for row in rows:
            meta = displayable_history_metadata(row.meta_data)
            if meta is None:
                continue
            history.append({
                "role": row.role,
                "content": strip_tui_local_context(_history_display_content(row.content)),
                "metadata": meta,
            })
        return {
            "session": {**_public_session_metadata(parent), "archived": parent.archived is True},
            "history": history,
            "total": total,
            "offset": page_offset,
            "limit": page_limit,
            "has_more_before": page_offset > 0,
            "has_more_after": page_offset + len(rows) < total,
        }


def resolve_endpoint_row(owner: str, endpoint_id: str | None) -> ModelEndpoint:
    """One enabled, owner-filtered ModelEndpoint row (explicit or default)."""
    from src.auth_helpers import owner_filter

    db = _db()
    try:
        query = owner_filter(
            db.query(ModelEndpoint).filter(ModelEndpoint.is_enabled == True),
            ModelEndpoint, owner,
        )
        if endpoint_id:
            row = query.filter(ModelEndpoint.id == endpoint_id).first()
            if row is None:
                raise SessionStoreError(
                    "Model endpoint no longer exists", status_code=400,
                )
            return row
        row = query.order_by(ModelEndpoint.updated_at.desc()).first()
        if row is None:
            raise SessionStoreError(
                "No registered model endpoint for this owner", status_code=400,
            )
        return row
    finally:
        db.close()


def validated_session_model(
    endpoint_row: Any, owner: str, model_hint: str | None, *, allow_live_bootstrap: bool = True,
) -> str:
    """Resolve configured choices before any optional, unconfigured-endpoint probe."""
    from routes.model_routes import registered_picker_model_ids
    from src.chatgpt_subscription import is_chatgpt_subscription_base
    from src.endpoint_resolver import build_chat_url, build_headers, normalize_base
    from src.llm_core import list_model_ids

    if is_chatgpt_subscription_base(endpoint_row.base_url or "") and endpoint_row.owner != owner:
        raise SessionStoreError("Model endpoint no longer exists")
    configured = registered_picker_model_ids(endpoint_row)
    has_inventory_state = any(
        str(getattr(endpoint_row, key, None) or "").strip()
        for key in ("cached_models", "pinned_models", "hidden_models")
    )
    if configured or has_inventory_state or not allow_live_bootstrap:
        return _resolve_session_model(
            configured, model_hint, empty_error="No selectable models at this endpoint",
        )

    endpoint_url = build_chat_url(normalize_base(endpoint_row.base_url or ""))
    headers = build_headers(endpoint_row.api_key, endpoint_row.base_url or "") if (
        endpoint_row.api_key
    ) else None
    inventory = list_model_ids(
        endpoint_url, timeout=3, headers=headers, owner=owner,
        endpoint_id=getattr(endpoint_row, "id", None),
    )
    return _resolve_session_model(inventory, model_hint, empty_error="Cannot reach /v1/models")


def _resolve_session_model(
    inventory: Iterable[str] | None, model_hint: str | None, *, empty_error: str,
) -> str:
    available = [model for model in inventory or () if isinstance(model, str) and model.strip()]
    if not available:
        raise SessionStoreError(empty_error)
    if model_hint:
        if model_hint in available:
            return model_hint
        # Only unqualified names may use a suffix alias, and only when the
        # registered endpoint resolves that alias to one unambiguous ID.
        if "/" not in model_hint:
            aliases = {candidate for candidate in available if candidate.rsplit("/", 1)[-1] == model_hint}
            if len(aliases) == 1:
                return next(iter(aliases))
            if aliases:
                raise SessionStoreError("Model name is ambiguous; select the exact registered ID")
        raise SessionStoreError("Model not found at the selected endpoint")
    non_chat = (
        "text-embedding", "embedding", "tts-", "whisper", "text-moderation",
        "moderation-", "dall-e", "rerank",
    )
    chat_ids = [m for m in available if not any(p in m.lower() for p in non_chat)]
    return (chat_ids or available)[0]


def create_owner_session(
    manager: Any, owner: str, *, name: str,
    endpoint_id: str | None, model_hint: str | None,
    cwd: str | None = None,
) -> Any:
    """Create one owner-scoped session from a registered endpoint.

    ``cwd`` (M5.3 increment 1) is the session's working directory: a
    client-supplied value is validated server-side (``vetted_session_cwd``)
    and an invalid selection is refused; when the caller does not choose one,
    the natural default applies — the execution account's HOME (local CLI/TUI
    clients pass their invoking shell ``pwd`` explicitly).
    """
    from datetime import timezone
    from uuid import uuid4

    from src.endpoint_resolver import build_chat_url, build_headers, normalize_base

    endpoint_row = resolve_endpoint_row(owner, endpoint_id)
    model = validated_session_model(endpoint_row, owner, model_hint)
    endpoint_url = build_chat_url(normalize_base(endpoint_row.base_url or ""))
    # Model validation and turn execution must use the same server-owned
    # endpoint credentials. The Web session route already persists these
    # headers; omitting them here makes Gateway-created turns fail with 401.
    headers = (
        build_headers(endpoint_row.api_key, endpoint_row.base_url or "")
        if endpoint_row.api_key else {}
    )
    session_cwd = None
    if cwd is not None and str(cwd).strip():
        from src.session_cwd import vetted_session_cwd

        session_cwd, reason = vetted_session_cwd(cwd)
        if session_cwd is None:
            raise SessionStoreError(f"Invalid working directory: {reason}", status_code=400)
    else:
        # Natural default at creation (M5.3 increment 1): the execution
        # account's HOME for authorized callers; local CLI/TUI clients pass
        # their invoking shell pwd explicitly. No binding for callers without
        # the workspace-backed tools.
        from src.tool_security import owner_is_admin_or_single_user

        if owner_is_admin_or_single_user(owner):
            from src.session_cwd import default_session_cwd_for_surface

            session_cwd, reason = default_session_cwd_for_surface("cli", remote=False)
            if session_cwd is None and cwd is not None:
                raise SessionStoreError(
                    f"Invalid working directory: {reason}", status_code=400,
                )
    session = manager.create_session(
        session_id=str(uuid4()),
        name=name or "",
        endpoint_url=endpoint_url,
        model=model,
        owner=owner,
        endpoint_id=getattr(endpoint_row, "id", None),
        headers=headers,
        cwd=session_cwd,
    )
    return session


def set_session_yolo_state(
    manager: Any, session: Any, owner: str, *, enabled: bool,
    expected_revision: int | None = None,
) -> bool:
    """Persist the opt-in YOLO state for ONE session (M5.3 increment 4).

    Owner-checked, session-scoped, revision-fenced (a stale expected_revision
    is refused), effective immediately, auditable, and reversible. The state
    never derives from model text and never leaks to another owner/session.
    """
    from core.database import utcnow_naive

    db = _db()
    try:
        row = db.query(DbSession).filter(DbSession.id == session.id).first()
        if row is None:
            raise SessionStoreError("Session no longer exists", status_code=404)
        current_revision = int(getattr(row, "revision", 0) or 0)
        if expected_revision is not None and int(expected_revision) != current_revision:
            raise SessionStoreError(
                "Session state changed since you last saw it; reload and retry.",
                status_code=409,
            )
        row.yolo_enabled = bool(enabled)
        row.revision = current_revision + 1
        row.updated_at = utcnow_naive()
        db.commit()
        session.yolo_enabled = bool(enabled)
        session.revision = row.revision
        return bool(enabled)
    finally:
        db.close()


def set_session_archived(
    manager: Any, admission: AdmittedSession, *, archived: bool, expected_revision: int | None = None,
) -> dict:
    """Change an already admitted conversation's state once per transition.

    A standalone Web principal may not have an owner ID. The update still
    fences the actual stored owner and incarnation. The Gateway requires
    an explicit owner before it enters this store.
    """
    try:
        session_id = require_admitted_session(admission)
    except AdmissionDenied as exc:
        raise SessionStoreError(exc.detail, status_code=exc.status_code) from exc
    owner = admission.principal.owner_id
    changed = "Session changed; reload before changing its archive state"
    try:
        with _db() as db:
            scope = db.query(DbSession).filter(DbSession.id == session_id)
            if owner is not None:
                scope = scope.filter(DbSession.owner == owner)
            stored = scope.with_entities(
                DbSession.owner, DbSession.incarnation_id, DbSession.revision,
                DbSession.archived, DbSession.updated_at,
            ).first()
            if stored is None:
                raise SessionStoreError("Session not found", status_code=404)
            stored_owner, incarnation, revision, old_flag, updated_at = stored
            if expected_revision is not None and expected_revision != revision:
                raise SessionStoreError(changed, status_code=409)
            confirmed_revision = revision
            if old_flag is not archived:
                values = {DbSession.archived: archived, DbSession.updated_at: utcnow_naive()}
                guard = scope.filter(
                    DbSession.owner == stored_owner, DbSession.incarnation_id == incarnation,
                    DbSession.revision == revision, DbSession.archived == old_flag,
                )
                if type(revision) is int:
                    confirmed_revision = revision + 1
                    values[DbSession.revision] = confirmed_revision
                else:
                    guard = guard.filter(DbSession.updated_at == updated_at)
                if guard.update(values, synchronize_session=False) != 1:
                    raise SessionStoreError(changed, status_code=409)
                db.commit()
    except SQLAlchemyError as exc:
        raise SessionStoreError("Failed to change session archive state", status_code=500) from exc

    cached = manager.sessions.get(session_id) if hasattr(manager, "sessions") else None
    if (cached is not None and getattr(cached, "owner", None) == stored_owner
            and getattr(cached, "incarnation_id", None) == incarnation):
        cached_revision = getattr(cached, "revision", None)
        if type(cached_revision) is not int or (
            type(confirmed_revision) is int and cached_revision <= confirmed_revision
        ):
            cached.archived = archived
            cached.revision = confirmed_revision
    return {"id": session_id, "archived": archived, "revision": confirmed_revision}


def update_owner_session(
    manager: Any, session: Any, owner: str | None, *, name: str | None = None,
    endpoint_id: str | None = None, model_hint: str | None = None,
    cwd: str | None = None, reasoning_effort: str | None = None,
    expected_revision: int | None = None,
    allow_live_model_bootstrap: bool = True,
    require_unbound_cwd: bool = False,
    allow_standalone_cwd: bool = False,
) -> Any:
    """Validate the entire patch, then commit one revision-checked update.

    The URL, binding, credentials, and visible choices come from the
    registered row. Only a client allowing bootstrap may query a provider
    when no inventory has been configured. The internal first-bind mode
    requires an already authorized Web workspace and never relocates a
    saved directory, even if another client binds one concurrently.
    """
    from src.endpoint_resolver import build_chat_url, build_headers, normalize_base
    from src.session_cwd import clearable_session_cwd

    changes: dict[str, Any] = {}
    if name is not None:
        changes["name"] = name
    if cwd is not None:
        clean_cwd, reason = clearable_session_cwd(cwd)
        if cwd and clean_cwd is None:
            raise SessionStoreError(f"Invalid working directory: {reason}")
        changes["cwd"] = clean_cwd
    if reasoning_effort is not None:
        clean_effort = reasoning_effort.strip().lower()
        if clean_effort and not (
            clean_effort in {"off", "low", "medium", "high", "max"}
            or (clean_effort.isascii() and clean_effort.isdecimal())
        ):
            raise SessionStoreError("reasoning_effort must be off, low, medium, high, max, or a token-budget number")
        changes["reasoning_effort"] = clean_effort or None

    session_id = session.id
    if (not owner and not (require_unbound_cwd or allow_standalone_cwd)) or getattr(session, "owner", None) != owner:
        raise SessionStoreError("Session no longer exists", status_code=404)
    if require_unbound_cwd and (
        not changes.get("cwd") or set(changes) != {"cwd"} or endpoint_id or model_hint
    ):
        raise SessionStoreError("An initial workspace bind only sets a working directory")
    if allow_standalone_cwd and (owner is not None or set(changes) != {"cwd"} or endpoint_id or model_hint):
        raise SessionStoreError("Only the standalone working directory can be updated")
    db = _db()
    try:
        snapshot = db.query(
            DbSession.incarnation_id, DbSession.revision, DbSession.updated_at, DbSession.thinking_mode,
            DbSession.endpoint_id, DbSession.cwd, DbSession.archived,
        ).filter(DbSession.id == session_id, DbSession.owner == owner).first()
    finally:
        db.close()
    if snapshot is None:
        raise SessionStoreError("Session no longer exists", status_code=404)
    incarnation, revision, updated_at, thinking_mode, current_endpoint_id, current_cwd, archived = snapshot
    def changed() -> SessionStoreError:
        return SessionStoreError("Session changed since it was loaded; reload and retry", status_code=409)
    if getattr(session, "incarnation_id", None) != incarnation:
        raise changed()
    if expected_revision is not None and expected_revision != revision:
        raise changed()
    if require_unbound_cwd and (
        archived or str(current_cwd or "").strip() or getattr(session, "revision", None) != revision
    ):
        raise changed()

    if model_hint or endpoint_id:
        endpoint_row = resolve_endpoint_row(owner, endpoint_id or current_endpoint_id)
        url = build_chat_url(normalize_base(endpoint_row.base_url or ""))
        model = validated_session_model(
            endpoint_row, owner, model_hint, allow_live_bootstrap=allow_live_model_bootstrap,
        )
        changes.update(
            model=model, endpoint_url=url, endpoint_id=endpoint_row.id,
            headers=build_headers(endpoint_row.api_key, endpoint_row.base_url or "") if endpoint_row.api_key else {},
        )
        if (thinking_mode or "").startswith("effort:"):
            from src.model_reasoning_levels import supported_reasoning_levels

            supported = supported_reasoning_levels(model, url)
            if thinking_mode[7:] not in supported:
                changes["thinking_mode"] = "on" if supported else "off"
                changes.setdefault("reasoning_effort", None)

    if not changes:
        return session
    values = {**changes, "updated_at": utcnow_naive()}
    if type(revision) is int:
        values["revision"] = revision + 1
    db = _db()
    try:
        query = db.query(DbSession).filter(
            DbSession.id == session_id, DbSession.owner == owner,
            DbSession.incarnation_id == incarnation, DbSession.revision == revision,
        )
        if revision is None:
            query = query.filter(DbSession.updated_at == updated_at)
        if require_unbound_cwd:
            query = query.filter(DbSession.cwd == current_cwd, DbSession.archived.is_not(True))
        if query.update(values, synchronize_session=False) != 1:
            raise changed()
        db.commit()
    finally:
        db.close()

    cached = manager.sessions.get(session_id) if hasattr(manager, "sessions") else None
    for target in (session,) if cached is session else (session, cached):
        if (target is None or getattr(target, "owner", None) != owner
                or getattr(target, "incarnation_id", None) != incarnation):
            continue
        new_revision = values.get("revision")
        cached_revision = getattr(target, "revision", None)
        if type(new_revision) is int and type(cached_revision) is int and cached_revision > new_revision:
            continue
        for field, value in changes.items():
            setattr(target, field, value)
        target.revision = new_revision
    return session
