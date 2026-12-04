"""M2.4 versioned public Gateway API (v1).

The single authenticated control plane: sessions, turns, events,
approvals, cancellation and capability discovery, all owner-scoped and
server-enforced. This router never invokes the Agent Loop or writes the
session database directly; it enters exclusively through the existing
Gateway facade (GatewayTurns), the detached run manager and the durable
turn records. Capability discovery never grants execution rights.
"""

import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Literal, Optional

from fastapi import APIRouter, HTTPException, Query, Request, Response
from starlette.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from routes.gateway_principal import principal_for_chat_request
from src.agent_profiles import PROFILE_ID_PATTERN, public_profile
from src.request_models import SavedMessageSearchRequest
from src.onboarding_progress import STEPS, OnboardingAction, OnboardingConflict, OnboardingStep
from src.gateway_agent_profile_context import load_admitted_profile_context
from src.gateway_admission import (
    AdmissionDenied, GatewayAdmission, SessionOwnership, require_active_input_session,
)
from src.gateway_text_launch import start_admitted_text_turn
from src.gateway_turn_records import TurnRecordError
from src.agent_profiles import MAX_MEMORY_RETENTION_DAYS
from src.profile_memory import (
    MAX_PROFILE_MEMORIES, MAX_PROFILE_MEMORY_CHARS, PROFILE_MEMORY_CATEGORY, PROFILE_MEMORY_FORMAT,
)

logger = logging.getLogger("mnerys.gateway_api")


router = APIRouter(prefix="/api/v1", tags=["gateway"])


class TurnCreateBody(BaseModel):
    session_id: str = Field(min_length=1, max_length=128)
    mode: str = Field(default="chat", pattern="^(chat|agent)$")
    message: str = Field(min_length=1, max_length=200_000)
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    profile_id: str | None = Field(default=None, pattern=PROFILE_ID_PATTERN)
    attachment_ids: list[str] = Field(default_factory=list, max_length=4)
    image_attachment_id: str | None = Field(default=None, min_length=1, max_length=256)


class ApprovalDecisionBody(BaseModel):
    decision: str = Field(pattern="^(approve|approve_task|deny)$")


class CancelBody(BaseModel):
    session_id: str = Field(min_length=1, max_length=128)


def _records_for(request: Request) -> Any:
    """The durable record store when the operator enabled it."""
    return getattr(request.app.state, "gateway_turn_records", None)


def _session_manager(request: Request) -> Any:
    return getattr(request.app.state, "session_manager", None)


def _require_owner(request: Request) -> str:
    principal = principal_for_chat_request(request)
    if principal.owner_id is None:
        raise HTTPException(
            status_code=401, detail="Gateway API requires an authenticated owner",
        )
    return principal.owner_id


def _admit(request: Request, session_id: str) -> tuple[Any, Any]:
    """Admit the caller against exactly one owner-scoped session."""
    owner = _require_owner(request)
    manager = _session_manager(request)
    if manager is None:
        raise HTTPException(status_code=503, detail="Session manager unavailable")
    getter = getattr(manager, "get_session", None)
    if callable(getter):
        try:
            session = getter(session_id)
        except KeyError:
            session = None
        if session is None and hasattr(manager, "sessions"):
            # Fixtures and in-memory managers keep sessions in the cache
            # only; the real manager hydrates from the database.
            session = manager.sessions.get(session_id)
        if session is None or getattr(session, "owner", None) != owner:
            raise HTTPException(status_code=404, detail="Session not found")
    else:
        session = manager.sessions.get(session_id)
        if session is None or getattr(session, "owner", None) != owner:
            raise HTTPException(status_code=404, detail="Session not found")
    admission = GatewayAdmission().admit(
        principal_for_chat_request(request), session_id,
        lambda _: SessionOwnership(owner_id=owner),
    )
    return admission, session


def _resolve_run(
    request: Request, turn_id: str, owner: str,
) -> tuple[Any, Any | None]:
    """Resolve a turn id to its typed run through the owner's sessions."""
    from src import agent_runs

    manager = _session_manager(request)
    if manager is None:
        return None, None
    for session in manager.sessions.values():
        if getattr(session, "owner", None) != owner:
            continue
        run = agent_runs.get_matching_run(session.id, turn_id, mode="typed")
        if run is not None:
            return run, session
    return None, None


async def _bounded_import_body(request: Request, *, mime: str, max_bytes: int, label: str) -> bytes:
    if (request.headers.get("content-type") != mime
            or request.headers.get("content-encoding", "identity").lower() != "identity"):
        raise AdmissionDenied(415, "Submit the matching uncompressed content type")
    length = request.headers.get("content-length")
    if length is not None and (not length.isascii() or not length.isdecimal() or len(length) > 10
                               or int(length) > max_bytes):
        raise AdmissionDenied(413, f"{label} must not exceed {max_bytes} bytes")
    payload = bytearray()
    async for chunk in request.stream():
        if len(payload) + len(chunk) > max_bytes:
            raise AdmissionDenied(413, f"{label} must not exceed {max_bytes} bytes")
        payload.extend(chunk)
    return bytes(payload)


@router.post("/attachments/text", status_code=201)
async def import_text_attachment(
    request: Request, response: Response, format: Literal["txt", "md"],
) -> dict:
    from src.gateway_owned_text_upload import MAX_IMPORTED_TEXT_BYTES, import_text_mime, store_owned_text_document

    owner, _epoch = _private_gateway_account(request, write=True)
    # A local filename is not needed in the upload or access logs.
    name = "text-attachment." + format
    try:
        mime = import_text_mime(name)
        payload = await _bounded_import_body(
            request, mime=mime, max_bytes=MAX_IMPORTED_TEXT_BYTES, label="Text imports",
        )
        attachment_id = await asyncio.to_thread(
            store_owned_text_document, request.app.state, owner=owner,
            origin="gateway-text:" + owner, name=name, payload=payload,
        )
    except AdmissionDenied as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    response.headers["Cache-Control"] = "no-store"
    return {"attachment_id": attachment_id}


@router.post("/attachments/image", status_code=201)
async def import_image_attachment(
    request: Request, response: Response, format: Literal["png", "jpg"],
) -> dict:
    from src.gateway_owned_image_upload import (
        MAX_IMPORTED_IMAGE_BYTES, import_image_mime, store_owned_image,
    )

    owner, _epoch = _private_gateway_account(request, write=True)
    try:
        payload = await _bounded_import_body(
            request, mime=import_image_mime(format), max_bytes=MAX_IMPORTED_IMAGE_BYTES, label="Image imports",
        )
        attachment_id = await asyncio.to_thread(
            store_owned_image, request.app.state, owner=owner, extension=format, payload=payload,
        )
    except AdmissionDenied as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    response.headers["Cache-Control"] = "no-store"
    return {"attachment_id": attachment_id}


def _enforce_gateway_turn_limits(request: Request, admission, session) -> None:
    auth = getattr(request.app.state, "auth_manager", None)
    if auth is None:
        return
    from routes.chat_helpers import enforce_owner_chat_limits

    owner = admission.principal.owner_id
    if not owner or owner not in auth.users:
        raise HTTPException(403, "An active account is required to start a turn")
    enforce_owner_chat_limits(auth, owner, session)


@router.post("/turns", status_code=201)
async def create_turn(body: TurnCreateBody, request: Request) -> dict:
    """Create one admitted turn with an idempotency key and start it detached.

    Execution runs through the same Gateway facade as the Web adapter;
    this router never calls the Agent Loop directly.
    """
    admission, session = _admit(request, body.session_id)
    if getattr(session, "incognito", False):
        raise HTTPException(status_code=403, detail="Incognito sessions are not gateway-turn eligible")
    try:
        require_active_input_session(session)
        await asyncio.to_thread(_enforce_gateway_turn_limits, request, admission, session)
        from src.gateway_attachment_context import validate_text_attachment_ids

        attachments = validate_text_attachment_ids(tuple(body.attachment_ids))
        if attachments and body.mode != "chat":
            raise AdmissionDenied(422, "Text attachments are available only in read-only chat mode")
        profile_context = load_admitted_profile_context(
            admission, session, body.session_id,
            profile_id=body.profile_id,
            use_default="profile_id" not in body.model_fields_set and body.image_attachment_id is None,
        )
        return start_admitted_text_turn(
            request.app.state, admission, session, body.message,
            mode=body.mode, idempotency_key=body.idempotency_key, profile_context=profile_context,
            **({"attachment_ids": attachments} if attachments else {}),
            **({"image_attachment_id": body.image_attachment_id} if body.image_attachment_id is not None else {}),
        )
    except AdmissionDenied as exc:
        raise HTTPException(status_code=int(exc.status_code or 403), detail=str(exc)) from exc
    except TurnRecordError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/turns/{turn_id}")
async def turn_snapshot(turn_id: str, request: Request, response: Response) -> dict:
    """Owner-scoped turn state snapshot (never executable authority)."""
    owner = _require_owner(request)
    response.headers["Cache-Control"] = "no-store"
    records = _records_for(request)
    if records is not None:
        turn = records.read_turn(turn_id=turn_id, owner=owner)
        if turn is not None:
            return {
                "turn_id": turn["id"],
                "session_id": turn["session_id"],
                "status": turn["status"],
                "terminal": turn["terminal_at"],
            }
    run, session = _resolve_run(request, turn_id, owner)
    if run is None:
        raise HTTPException(status_code=404, detail="Turn not found")
    outcome = getattr(getattr(run, "outcome", None), "state", None)
    status = outcome if outcome in {"completed", "cancelled", "failed", "interrupted", "awaiting_approval"} else run.status
    return {"turn_id": run.run_id, "session_id": session.id, "status": status, "terminal": None}


@router.get("/turns/{turn_id}/saved-view")
def saved_turn_view(
    turn_id: str, request: Request, response: Response,
    after_text: int | None = Query(default=None, ge=0, le=10_000_000),
) -> dict:
    from routes.turn_view_routes import read_saved_turn

    owner = _require_owner(request)
    response.headers["Cache-Control"] = "private, no-store"
    return read_saved_turn(request, turn_id, owner, after_text)


@router.get("/turns/{turn_id}/events")
async def turn_events(
    turn_id: str, request: Request, after_seq: int = 0,
    limit: int | None = Query(default=None, ge=1, le=500),
) -> StreamingResponse:
    """SSE replay of ordered, sanitized typed events (explicit gaps kept)."""
    owner = _require_owner(request)
    if type(after_seq) is not int or after_seq < 0 or after_seq > 10_000_000:
        raise HTTPException(status_code=422, detail="Invalid after_seq cursor")

    records = _records_for(request)
    if records is not None and (
        records.read_turn(turn_id=turn_id, owner=owner) is not None
    ):
        return StreamingResponse(
            _replay_records(records, turn_id, owner, after_seq, limit),
            media_type="text/event-stream", headers={"Cache-Control": "no-store"},
        )
    run, _session = _resolve_run(request, turn_id, owner)
    if run is None:
        raise HTTPException(status_code=404, detail="Turn not found")
    return StreamingResponse(
        _replay_run_buffer(run, after_seq, limit), media_type="text/event-stream",
        headers={"Cache-Control": "no-store"},
    )


@router.post("/turns/{turn_id}/cancel")
async def cancel_turn(turn_id: str, body: CancelBody, request: Request) -> dict:
    """Cancel exactly one owner-scoped turn by its exact id."""
    owner = _require_owner(request)
    records = _records_for(request)
    turn = records.read_turn(turn_id=turn_id, owner=owner) if records is not None else None
    run, session = _resolve_run(request, turn_id, owner)
    if (turn and turn["session_id"] != body.session_id) or (session and session.id != body.session_id):
        raise HTTPException(status_code=404, detail="Turn not found")
    from src import agent_runs

    if turn:
        _admission, admitted_session = _admit(request, body.session_id)
        if turn["incarnation_id"] != (getattr(admitted_session, "incarnation_id", None) or ""):
            raise HTTPException(status_code=404, detail="Turn not found")
        if turn["policy_version"] == "web-recovery-v1":
            run = agent_runs.get_matching_run(body.session_id, turn_id, mode="sse")
        if turn["status"] == "cancelled":
            return {"turn_id": turn_id, "status": "cancelled"}
        if turn["status"] != "running":
            raise HTTPException(status_code=409, detail="Turn is no longer cancellable")
    elif run is None:
        raise HTTPException(status_code=404, detail="Turn not found")

    if run is None:
        raise HTTPException(status_code=409, detail="No active worker confirmed cancellation for this turn")
    outcome = getattr(run.outcome, "state", None)
    if outcome in {"completed", "failed", "interrupted"} or (
        outcome != "cancelled" and not agent_runs.stop(body.session_id, turn_id)
    ):
        raise HTTPException(status_code=409, detail="Turn is no longer cancellable")

    if turn and not records.finalize_with_event(
        turn_id=turn_id, owner=owner, status="cancelled",
        kind="turn.cancelled", payload={"effects": "unknown"},
    ):
        current = records.read_turn(turn_id=turn_id, owner=owner)
        if current is None or current["status"] != "cancelled":
            raise HTTPException(status_code=409, detail="The Gateway could not confirm a cancelled turn")
    return {"turn_id": turn_id, "status": "cancelled"}


@router.post("/approvals/{approval_id}/decision")
async def approval_decision(
    approval_id: str, body: ApprovalDecisionBody, request: Request,
) -> dict:
    """One-use owner-checked approval decision against the shared store."""
    session_id = request.query_params.get("session_id")
    if not session_id:
        raise HTTPException(status_code=422, detail="session_id query parameter required")
    admission, session = _admit(request, session_id)
    store = getattr(request.app.state, "tool_approval_store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="Approval store unavailable")
    try:
        decision = request.app.state.gateway_turns.decide_tool_approval(
            admission, approval_id, body.decision,
            plan_mode=False, internal_tool_request=False, store=store,
            records=_records_for(request), session=session,
        )
    except AdmissionDenied as exc:
        raise HTTPException(
            status_code=int(exc.status_code or 403), detail=str(exc),
        ) from exc
    return {
        "approval_id": str(approval_id),
        "decision": decision.decision,
        "status": "consumed" if decision.decision != "deny" else "denied",
    }


@router.get("/sessions")
def list_sessions(request: Request, response: Response, archived: bool = False) -> dict:
    """Read the account's visible, durable conversations; never return stale cache rows."""
    from src.gateway_session_store import SessionStoreError, list_owner_sessions

    owner = _require_owner(request)
    try:
        items = list_owner_sessions(owner, archived=archived)
    except SessionStoreError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
    response.headers["Cache-Control"] = "private, no-store"
    return {"sessions": items}


class SessionCreateBody(BaseModel):
    """Owner-scoped session creation hints; the server validates everything.

    Delegated credentials can never supply raw endpoint URLs or API keys:
    the endpoint resolves from registered, owner-filtered rows only.
    """

    name: str = Field(default="", max_length=200)
    endpoint_id: Optional[str] = Field(default=None, max_length=128)
    model: Optional[str] = Field(default=None, max_length=256)
    # M5.3 increment 1: the session's working directory. A local CLI/TUI
    # client passes its invoking shell pwd; the value is validated
    # server-side and persisted as the authoritative session CWD.
    cwd: Optional[str] = Field(default=None, max_length=4096)


class SessionUpdateBody(BaseModel):
    name: Optional[str] = Field(default=None, max_length=200)
    endpoint_id: Optional[str] = Field(default=None, max_length=128)
    model: Optional[str] = Field(default=None, max_length=256)
    # Selected working directory: a non-empty validated value becomes the
    # session's authoritative CWD; an empty string clears the selection.
    cwd: Optional[str] = Field(default=None, max_length=4096)
    # M5.4 increment 4: the owner's provider-independent reasoning preference
    # (off/low/medium/high/max or an explicit token-budget number); an empty
    # string clears it. Translated per-model at request time.
    reasoning_effort: Optional[str] = Field(default=None, max_length=32)
    expected_revision: Optional[int] = Field(default=None, strict=True, ge=0)


class YoloToggleBody(BaseModel):
    """Explicit opt-in YOLO toggle: deliberate user action + confirmation."""
    enabled: bool
    # Enabling REQUIRES confirmed=true in the same request (the user's
    # explicit acknowledgment that ordinary approval prompts may be skipped).
    confirmed: bool = False
    # Optional optimistic-concurrency guard: the caller's last-known session
    # revision; a mismatch is refused (stale concurrent updates).
    expected_revision: Optional[int] = None


@router.post("/sessions", status_code=201)
async def create_session(body: SessionCreateBody, request: Request) -> dict:
    """Create one owner-scoped session from registered endpoints only."""
    owner = _require_owner(request)
    manager = _session_manager(request)
    if manager is None:
        raise HTTPException(status_code=503, detail="Session manager unavailable")
    from src.gateway_session_store import (
        SessionStoreError,
        create_owner_session,
    )

    try:
        session = create_owner_session(
            manager, owner,
            name=body.name or "",
            endpoint_id=(body.endpoint_id or "").strip() or None,
            model_hint=(body.model or "").strip() or None,
            cwd=body.cwd,
        )
    except SessionStoreError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    try:
        from src.event_bus import fire_event

        fire_event("session_created", owner)
    except Exception:
        logger.warning("session_created event delivery failed", exc_info=True)
    return {
        "id": session.id,
        "session_id": session.id,
        "name": session.name,
        "model": session.model,
        "mode": "chat",
        "cwd": getattr(session, "cwd", None),
    }


@router.post("/sessions/search")
def search_sessions(body: SavedMessageSearchRequest, request: Request, response: Response) -> dict:
    """Search only owner-visible saved transcript text, never provider data."""
    from src.gateway_session_search import search_saved_messages
    from src.gateway_session_store import SessionStoreError

    owner = _require_owner(request)
    try:
        results = search_saved_messages(body.q, owner=owner, limit=body.limit, archived=body.archived)
    except SessionStoreError as exc:
        raise HTTPException(exc.status_code, str(exc)) from None
    response.headers["Cache-Control"] = "private, no-store"
    return results


@router.get("/sessions/{session_id}")
def session_detail(
    session_id: str, request: Request, response: Response, limit: int = 200, offset: int = 0,
) -> dict:
    """Owner-scoped session metadata plus persisted, sanitized history."""
    owner = _require_owner(request)
    response.headers["Cache-Control"] = "private, no-store"
    from src.gateway_session_store import SessionStoreError, session_history_page

    try:
        return session_history_page(
            session_id, owner=owner, limit=limit, offset=offset,
        )
    except SessionStoreError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@router.get("/sessions/{session_id}/export")
def export_gateway_session(session_id: str, request: Request, response: Response) -> dict:
    from src.gateway_session_export import read_session_export
    from src.gateway_session_store import SessionStoreError

    owner = _require_owner(request)
    try:
        doc = read_session_export(session_id, owner=owner)
    except SessionStoreError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return doc


@router.get("/sessions/{session_id}/image-input")
def check_session_image_input(session_id: str, request: Request, response: Response) -> dict:
    from src.gateway_image_input import require_gateway_image_route

    admission, session = _admit(request, session_id)
    try:
        if getattr(session, "incognito", False):
            raise AdmissionDenied(403, "Images require a saved conversation")
        if getattr(request.app.state, "text_persistence", None) is None:
            raise AdmissionDenied(503, "Images require the trusted persisted chat writer")
        _enforce_gateway_turn_limits(request, admission, session)
        require_gateway_image_route(admission, session)
    except AdmissionDenied as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return {"session_id": session_id, "image_input": True}


@router.get("/sessions/{session_id}/turns")
def list_session_turns(
    session_id: str, request: Request, response: Response,
    limit: int = Query(default=25, ge=1, le=100),
) -> dict:
    """Discover exact existing turn IDs, without reading content or model state."""
    owner = _require_owner(request)
    records = _records_for(request)
    if records is None:
        raise HTTPException(503, "Saved turns are unavailable")
    turns = records.list_current_session_turns(session_id=session_id, owner=owner, limit=limit)
    if turns is None:
        raise HTTPException(404, "Conversation not found")
    response.headers["Cache-Control"] = "private, no-store"
    return {"session_id": session_id, "turns": turns}


@router.get("/sessions/{session_id}/archive-link")
def archive_link(session_id: str, request: Request, response: Response) -> dict:
    """Confirm that a signed-in deep link may show this archive's history."""
    from src.gateway_session_store import SessionStoreError, archived_conversation_link

    owner = _require_owner(request)
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return archived_conversation_link(session_id, owner=owner)
    except SessionStoreError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


@router.get("/sessions/{session_id}/settings")
def conversation_settings(session_id: str, request: Request, response: Response) -> dict:
    from src.gateway_session_store import SessionStoreError, read_session_settings

    owner = _require_owner(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        return read_session_settings(session_id, owner=owner)
    except SessionStoreError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@router.get("/sessions/{session_id}/limits")
async def session_model_limits(session_id: str, request: Request, response: Response) -> dict:
    """Return model limits labelled with the exact persisted route used for the probe."""
    from src.gateway_session_store import SessionStoreError, read_session_limits_route
    from src.session_model_limits import limits_for_session

    _admission, session = _admit(request, session_id)
    owner = _require_owner(request)
    try:
        route = await run_in_threadpool(
            read_session_limits_route, session_id, owner=owner, incarnation_id=getattr(session, "incarnation_id", None),
        )
    except SessionStoreError as exc:
        raise HTTPException(exc.status_code, str(exc)) from None
    limits = await run_in_threadpool(limits_for_session, route, owner)
    response.headers["Cache-Control"] = "private, no-store"
    return {
        **limits, "session_id": session_id, "model": route.model,
        "endpoint_id": route.endpoint_id, "revision": route.revision,
    }


@router.get("/sessions/{session_id}/approvals")
async def session_approvals(session_id: str, request: Request, response: Response) -> dict:
    """Owner-scoped durable approval projections for one session."""
    owner = _require_owner(request)
    records = _records_for(request)
    if records is None:
        raise HTTPException(status_code=503, detail="Durable approval records unavailable")
    try:
        items = records.list_current_session_approvals(owner=owner, session_id=session_id)
    except TurnRecordError:
        raise HTTPException(status_code=404, detail="Conversation not found") from None
    if items is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    response.headers["Cache-Control"] = "private, no-store"
    return {"approvals": items}


@router.get("/approvals/{approval_id}")
async def approval_preview(
    approval_id: str, request: Request, response: Response, summary: bool = False,
) -> dict:
    """One owner-checked pending approval display card (never consumed)."""
    session_id = request.query_params.get("session_id")
    if not session_id:
        raise HTTPException(status_code=422, detail="session_id query parameter required")
    admission, _session = _admit(request, session_id)
    store = getattr(request.app.state, "tool_approval_store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="Approval store unavailable")
    peek = getattr(store, "peek", None)
    if not callable(peek):
        raise HTTPException(status_code=503, detail="Approval store cannot preview")
    pending = peek(approval_id)
    owner = _require_owner(request)
    public_payload = getattr(pending, "public_payload", None) if pending is not None else None
    if (
        pending is None
        or not callable(public_payload)
        or getattr(pending, "owner", None) != owner.strip().casefold()
        or getattr(pending, "session_id", None) != session_id
    ):
        # Foreign, expired or unknown approvals are indistinguishable.
        raise HTTPException(status_code=404, detail="Approval not found")
    payload = public_payload()
    if not isinstance(payload, dict):
        raise HTTPException(status_code=503, detail="Approval display unavailable")
    response.headers["Cache-Control"] = "no-store"
    if summary:
        action = payload.get("action")
        if not isinstance(action, dict):
            raise HTTPException(status_code=503, detail="Approval display unavailable")
        return {
            "approval_id": approval_id, "session_id": session_id,
            "action": {"tool": action.get("tool"), "effects": action.get("effects", [])},
        }
    # Credential eligibility is only a display hint. The decision route
    # still checks the exact, current approval and consumes it once.
    return {**payload, "decision_allowed_here": admission.principal.credential_kind == "browser"}


@router.patch("/sessions/{session_id}")
async def update_session(
    session_id: str, body: SessionUpdateBody, request: Request,
) -> dict:
    """Owner-scoped session preference update (name, model, endpoint).

    Model and endpoint hints are validated against the server registry;
    raw endpoint URLs and API keys are never accepted on this API.
    """
    _admission, session = _admit(request, session_id)
    manager = _session_manager(request)
    owner = _require_owner(request)
    from src.gateway_session_store import SessionStoreError, update_owner_session

    try:
        session = update_owner_session(
            manager, session, owner,
            name=(body.name or "").strip() or None,
            endpoint_id=(body.endpoint_id or "").strip() or None,
            model_hint=(body.model or "").strip() or None,
            cwd=body.cwd,
            reasoning_effort=body.reasoning_effort, expected_revision=body.expected_revision,
        )
    except SessionStoreError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return {
        "id": session.id,
        "name": getattr(session, "name", None),
        "model": getattr(session, "model", None),
        "endpoint_id": getattr(session, "endpoint_id", None),
        "mode": getattr(session, "mode", "chat"),
        "cwd": getattr(session, "cwd", None),
        "reasoning_effort": getattr(session, "reasoning_effort", None),
        "revision": getattr(session, "revision", None),
    }


class SessionArchiveBody(BaseModel):
    archived: bool = Field(strict=True)
    expected_revision: int | None = Field(default=None, strict=True, ge=0)


@router.post("/sessions/{session_id}/archive")
def archive_session(session_id: str, body: SessionArchiveBody, request: Request, response: Response) -> dict:
    """Reversibly archive or restore the named conversation without touching history."""
    from src.gateway_session_store import SessionStoreError, durable_session_ownership, set_session_archived

    _require_owner(request)
    manager = _session_manager(request)
    if manager is None:
        raise HTTPException(503, "Session manager unavailable")
    try:
        admission = GatewayAdmission().admit(
            principal_for_chat_request(request), session_id, durable_session_ownership,
        )
        response.headers["Cache-Control"] = "private, no-store"
        return set_session_archived(
            manager, admission, archived=body.archived, expected_revision=body.expected_revision,
        )
    except (AdmissionDenied, SessionStoreError) as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


@router.post("/sessions/{session_id}/yolo")
async def set_yolo_mode(session_id: str, body: YoloToggleBody, request: Request) -> dict:
    """Explicitly enable or disable opt-in YOLO for ONE session.

    Server-owned, owner-scoped session state: enabling requires an explicit
    user confirmation that ordinary approval prompts may be skipped
    (``confirmed: true`` in the same request) — selecting Agent mode, opening
    a project, resuming a conversation, or any model-generated text never
    activates it. State is persisted on the session row (survives reconnects
    and restart recovery), revision-fenced against stale concurrent updates,
    revocable immediately, and audited with the authenticated owner.
    """
    _admission, session = _admit(request, session_id)
    owner = _require_owner(request)
    if type(body.enabled) is not bool:
        raise HTTPException(400, "enabled must be a boolean")
    if body.enabled and not body.confirmed:
        raise HTTPException(
            400,
            "Enabling YOLO requires explicit confirmation that ordinary "
            "approval prompts may be skipped for this session.",
        )
    from src.gateway_session_store import SessionStoreError, set_session_yolo_state

    try:
        effective = set_session_yolo_state(
            manager=_session_manager(request),
            session=session,
            owner=owner,
            enabled=body.enabled,
            expected_revision=body.expected_revision,
        )
    except SessionStoreError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    try:
        from src.event_bus import fire_event

        fire_event("session_yolo_changed", owner, enabled=body.enabled)
    except Exception:
        logger.warning("session_yolo_changed event delivery failed", exc_info=True)
    return {
        "session_id": session_id,
        "yolo_enabled": effective,
        "revision": getattr(session, "revision", None),
    }


@router.get("/models/metadata")
async def model_metadata_view(
    request: Request, response: Response, model: str = Query(..., min_length=1, max_length=256),
    endpoint: str = Query("", max_length=2048), provider: str | None = Query(None, max_length=64),
) -> dict:
    """Read private cached metadata without probing a provider."""
    owner = _require_owner(request)
    from src.model_metadata import models_dev_catalog, resolve_model_metadata

    # Endpoint-reported metadata only (none here): the resolver's built-in
    # level already handles known-table values with honest heuristic
    # provenance — never mislabel them as provider-reported.
    provider_reported = None
    # The provider identity for override matching: an explicit query param
    # wins, else the endpoint URL's protocol detection (never a guess from
    # the model name).
    provider_hint = provider or None
    if not provider_hint and endpoint:
        from src.llm_core import _detect_provider

        provider_hint = _detect_provider(endpoint)
    metadata = resolve_model_metadata(
        provider_hint, model, endpoint or None, owner=owner, provider_reported=provider_reported,
        allow_network=False,
    )
    _, freshness = models_dev_catalog()
    response.headers["Cache-Control"] = "private, no-store"
    return {
        **metadata.to_dict(),
        "catalog_freshness": {
            k: v for k, v in freshness.items() if k != "catalog"
        },
    }


class ModelOverrideBody(BaseModel):
    provider_id: str = Field(max_length=64)
    model_id: str = Field(max_length=256)
    fields: dict


@router.put("/models/metadata/override")
async def set_model_metadata_override(body: ModelOverrideBody, request: Request) -> dict:
    """Apply owner-scoped per-field trusted overrides (validated, audited)."""
    owner = _require_owner(request)
    from src.model_metadata import model_overrides

    try:
        result = model_overrides().set_override(
            owner, body.provider_id, body.model_id, body.fields,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    try:
        from src.event_bus import fire_event

        fire_event("model_metadata_override_changed", owner)
    except Exception:
        logger.warning("model_metadata_override_changed delivery failed", exc_info=True)
    return result


@router.delete("/models/metadata/override")
async def remove_model_metadata_override(request: Request, provider: str, model: str) -> dict:
    owner = _require_owner(request)
    from src.model_metadata import model_overrides

    if not model_overrides().remove_override(owner, provider, model):
        raise HTTPException(404, "No saved override for this model")
    return {"removed": f"{provider}:{model}"}


@router.get("/models/metadata/overrides")
async def list_model_metadata_overrides(request: Request) -> dict:
    owner = _require_owner(request)
    from src.model_metadata import model_overrides

    return {"overrides": model_overrides().list_overrides(owner)}


@router.post("/models/metadata/refresh")
async def refresh_model_metadata(request: Request) -> dict:
    """Controlled models.dev refresh (no billable inference; ETag-aware)."""
    _require_owner(request)
    from src.model_metadata import refresh_models_dev_catalog

    return refresh_models_dev_catalog(force=True)


@router.get("/provider-accounts")
async def provider_account_status(request: Request, response: Response) -> dict:
    """Recent private observations from this owner's admitted requests.

    No provider probes, subscription claims, or account-wide usage totals.
    Do not publish the shared selection pool or another account's activity.
    """
    from src.gateway_reminders import active_account_epoch
    from src.provider_accounts import account_health_projection

    owner = _require_owner(request)
    users = getattr(getattr(request.app.state, "auth_manager", None), "users", None)
    epoch = active_account_epoch(users, owner)
    response.headers["Cache-Control"] = "private, no-store"
    return {"scope": "account_observations",
            "accounts": account_health_projection(owner, epoch) if epoch is not None else []}


@router.get("/approval-rules")
async def list_approval_rules(request: Request) -> dict:
    """Owner-scoped saved approval rules (inspectable, revocable)."""
    owner = _require_owner(request)
    from src.tool_approval_rules import list_scoped_rules

    return {"rules": list_scoped_rules(owner)}


@router.delete("/approval-rules/{rule_id}")
async def revoke_approval_rule(rule_id: str, request: Request) -> dict:
    """Revoke one saved approval rule (owner-checked)."""
    owner = _require_owner(request)
    from src.tool_approval_rules import revoke_scoped_rule

    if not revoke_scoped_rule(owner, rule_id):
        raise HTTPException(status_code=404, detail="Saved rule not found")
    return {"revoked": rule_id}


class ReasoningPreferenceBody(BaseModel):
    effort: str = Field(min_length=1, max_length=16)


@router.get("/reasoning")
async def get_reasoning_preference(request: Request) -> dict:
    """One owner-scoped preference for all clients and LLM work roles."""
    owner = _require_owner(request)
    from src.global_reasoning import CHOICES, global_preference
    return {"effort": global_preference(owner), "choices": list(CHOICES),
            "scope": "account", "roles": ["chat", "utility", "research"]}


@router.put("/reasoning")
async def put_reasoning_preference(body: ReasoningPreferenceBody, request: Request) -> dict:
    """Store one account preference without changing another user's sessions."""
    owner = _require_owner(request)
    from src.global_reasoning import CHOICES, normalize_preference
    from routes.prefs_routes import set_user_preference
    try:
        effort = normalize_preference(body.effort)
    except ValueError as exc:
        raise HTTPException(400, "Unsupported reasoning preference") from exc
    # Update only this key under the preference store lock. A full snapshot
    # written after another client's update could revert its unrelated settings.
    # Explicit Auto is a nonempty owner override, not the global default.
    try:
        await run_in_threadpool(set_user_preference, owner, "default_reasoning_effort", effort)
    except (OSError, ValueError):
        raise HTTPException(503, "Reasoning preference is unavailable") from None
    return {"effort": effort, "choices": list(CHOICES),
            "scope": "account", "roles": ["chat", "utility", "research"]}



class OnboardingPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: OnboardingAction
    revision: int = Field(ge=0, le=(1 << 53) - 1)
    step: OnboardingStep | None = None


def _private_gateway_account(request: Request, *, write: bool) -> tuple[str, float]:
    principal = principal_for_chat_request(request)
    if not principal.owner_id or principal.credential_kind not in {"browser", "bearer"}:
        raise HTTPException(401, "This action requires an authenticated account")
    if write and principal.credential_kind == "browser" and (
        request.headers.get("origin") != str(request.base_url).rstrip("/")
        or request.headers.get("sec-fetch-site") not in (None, "same-origin")
    ):
        raise HTTPException(403, "This action requires a same-origin browser request")
    from src.gateway_reminders import active_account_epoch

    users = getattr(getattr(request.app.state, "auth_manager", None), "users", None) or {}
    if principal.owner_id not in users:
        raise HTTPException(401, "This action requires an active account")
    created = active_account_epoch(users, principal.owner_id)
    if created is None:
        raise HTTPException(503, "Account lifetime is unavailable")
    return principal.owner_id, created


@router.get("/onboarding")
def get_onboarding(request: Request, response: Response) -> dict:
    from routes.prefs_routes import read_onboarding_for_owner

    owner, created = _private_gateway_account(request, write=False)
    response.headers["Cache-Control"] = "no-store"
    try:
        progress = read_onboarding_for_owner(owner, created)
    except (OSError, ValueError):
        raise HTTPException(503, "Onboarding progress is unavailable") from None
    return {**progress.to_storage(), "steps": STEPS}


@router.patch("/onboarding")
def patch_onboarding(body: OnboardingPatch, request: Request, response: Response) -> dict:
    from routes.prefs_routes import update_onboarding_for_owner

    owner, created = _private_gateway_account(request, write=True)
    if (body.action == "review") != (body.step is not None):
        raise HTTPException(422, "Only review requires a checklist step")
    response.headers["Cache-Control"] = "no-store"
    try:
        progress = update_onboarding_for_owner(owner, created, **body.model_dump())
    except OnboardingConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except (OSError, ValueError):
        raise HTTPException(503, "Onboarding progress is unavailable") from None
    return {**progress.to_storage(), "steps": STEPS}



def _workflow_view(request: Request, view: str, *args, limit: int) -> dict:
    owner = _require_owner(request)
    store = getattr(request.app.state, "gateway_workflow_views", None)
    if store is None:
        raise HTTPException(503, "Workflow history unavailable")
    try:
        if view == "notifications":
            from src.gateway_reminders import active_account_epoch

            users = getattr(getattr(request.app.state, "auth_manager", None), "users", None)
            value = store.notifications(owner, limit=limit, epoch=active_account_epoch(users, owner))
        else:
            value = getattr(store, view)(owner, *args, limit=limit)
    except Exception as exc:
        logger.warning("Workflow history unavailable (%s)", type(exc).__name__)
        raise HTTPException(503, "Workflow history unavailable") from None
    if value is None:
        raise HTTPException(404, "Workflow not found")
    return value


@router.get("/workflows")
def workflows(
    request: Request, response: Response, limit: int = Query(50, ge=1, le=100),
    status: Literal["active", "paused"] | None = Query(None),
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    if status is not None:
        return _workflow_view(request, "workflows", status, limit=limit)
    return _workflow_view(request, "workflows", limit=limit)


@router.get("/workflows/notifications")
def workflow_notifications(request: Request, response: Response, limit: int = Query(50, ge=1, le=100)) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    return _workflow_view(request, "notifications", limit=limit)


class WebReminderCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    key: str = Field(pattern=r"^[A-Za-z0-9_-]{8,128}$")
    name: str = Field(min_length=1, max_length=120)
    message: str = Field(min_length=1, max_length=500)
    scheduled_at: str = Field(min_length=20, max_length=40)


class WebReminderRevision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_revision: int = Field(ge=0, le=(1 << 53) - 1)


class WebReminderReschedule(WebReminderRevision):
    scheduled_at: str = Field(min_length=20, max_length=40)


def _reminder_context(request: Request, *, write: bool):
    owner, epoch = _private_gateway_account(request, write=write)
    store = getattr(request.app.state, "gateway_reminders", None)
    if store is None:
        raise HTTPException(503, "Private Web reminders are unavailable")
    return store, owner, epoch


def _utc_reminder_instant(value: str) -> datetime:
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])", value) is None:
        raise ValueError("Use an ISO timestamp with an explicit UTC offset, including seconds")
    raw = value[:-1] + "+00:00" if value.endswith("Z") else value
    if raw.endswith("-00:00"):
        raise ValueError("Use a known UTC offset")
    try:
        return datetime.fromisoformat(raw).astimezone(timezone.utc).replace(tzinfo=None)
    except (ValueError, OverflowError):
        raise ValueError("Use an ISO timestamp with a valid UTC offset") from None


@router.get("/workflows/reminders")
def reminders(
    request: Request, response: Response, limit: int = Query(50, ge=1, le=100),
    include_paused: bool = False,
) -> dict:
    store, owner, epoch = _reminder_context(request, write=False)
    response.headers["Cache-Control"] = "no-store"
    listed = store.list_for_owner(owner=owner, epoch=epoch, limit=limit, include_paused=include_paused)
    if include_paused:
        listed["pause_resume"] = True
        listed["scheduling_enabled"] = getattr(request.app.state, "gateway_reminders_scheduling", True) is True
    return listed


@router.post("/workflows/reminders", status_code=201)
def schedule_reminder(body: WebReminderCreate, request: Request, response: Response) -> dict:
    from src.gateway_reminders import ReminderConflict

    store, owner, epoch = _reminder_context(request, write=True)
    if getattr(request.app.state, "gateway_reminders_scheduling", True) is not True:
        raise HTTPException(503, "The private Web reminder runner is disabled")
    name, message = body.name.strip(), body.message.strip()
    if (not name or not message or not all(char.isprintable() for char in name)
            or not all(char.isprintable() or char in "\n\t" for char in message)):
        raise HTTPException(422, "Name and message must be readable text")
    try:
        record, replayed = store.create(
            owner=owner, epoch=epoch, key=body.key, name=name, message=message,
            scheduled_at=_utc_reminder_instant(body.scheduled_at),
            now=datetime.now(timezone.utc).replace(tzinfo=None),
        )
    except ReminderConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    response.status_code = 200 if replayed else 201
    response.headers["Cache-Control"] = "no-store"
    return record


@router.patch("/workflows/reminders/{reminder_id}")
def reschedule_reminder(
    reminder_id: str, body: WebReminderReschedule, request: Request, response: Response,
) -> dict:
    return _set_reminder_time(reminder_id, body, request, response)


@router.patch("/workflows/reminders/{reminder_id}/resume")
def resume_reminder(
    reminder_id: str, body: WebReminderReschedule, request: Request, response: Response,
) -> dict:
    return _set_reminder_time(reminder_id, body, request, response, resume=True)


def _set_reminder_time(
    reminder_id: str, body: WebReminderReschedule, request: Request, response: Response, *, resume: bool = False,
) -> dict:
    from src.gateway_reminders import ReminderConflict

    store, owner, epoch = _reminder_context(request, write=True)
    if getattr(request.app.state, "gateway_reminders_scheduling", True) is not True:
        raise HTTPException(503, "The private Web reminder runner is disabled")
    try:
        record = store.reschedule(
            reminder_id, owner=owner, epoch=epoch, expected_revision=body.expected_revision,
            resume=resume, scheduled_at=_utc_reminder_instant(body.scheduled_at),
            now=datetime.now(timezone.utc).replace(tzinfo=None),
        )
    except ReminderConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    if record is None:
        raise HTTPException(404, "Reminder not found")
    response.headers["Cache-Control"] = "no-store"
    return record


@router.patch("/workflows/reminders/{reminder_id}/pause")
def pause_reminder(
    reminder_id: str, body: WebReminderRevision, request: Request, response: Response,
) -> dict:
    from src.gateway_reminders import ReminderConflict

    store, owner, epoch = _reminder_context(request, write=True)
    try:
        record = store.pause(reminder_id, owner=owner, epoch=epoch, expected_revision=body.expected_revision)
    except ReminderConflict as exc:
        raise HTTPException(409, str(exc)) from None
    if record is None:
        raise HTTPException(404, "Reminder not found")
    response.headers["Cache-Control"] = "no-store"
    return record


@router.post("/workflows/reminders/{reminder_id}/cancel")
def cancel_reminder(reminder_id: str, request: Request, response: Response) -> dict:
    return _cancel_reminder(reminder_id, request, response)


@router.patch("/workflows/reminders/{reminder_id}/cancel")
def cancel_reviewed_reminder(
    reminder_id: str, body: WebReminderRevision, request: Request, response: Response,
) -> dict:
    return _cancel_reminder(reminder_id, request, response, expected_revision=body.expected_revision)


def _cancel_reminder(reminder_id: str, request: Request, response: Response, *, expected_revision=None) -> dict:
    from src.gateway_reminders import ReminderConflict

    store, owner, epoch = _reminder_context(request, write=True)
    try:
        record = store.cancel(reminder_id, owner=owner, epoch=epoch, expected_revision=expected_revision)
    except ReminderConflict as exc:
        raise HTTPException(409, str(exc)) from None
    if record is None:
        raise HTTPException(404, "Reminder not found")
    response.headers["Cache-Control"] = "no-store"
    return record


@router.get("/workflows/{workflow_id}/runs")
def workflow_runs(
    workflow_id: str, request: Request, response: Response, limit: int = Query(50, ge=1, le=100),
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return {**_workflow_view(request, "runs", workflow_id, limit=limit), "workflow_id": workflow_id}


@router.get("/models")
async def discovery_models(request: Request, response: Response) -> dict:
    """Capability discovery: model ids and names, never credentials."""
    owner = _require_owner(request)
    registry = getattr(request.app.state, "model_discovery", None)
    if registry is None:
        raise HTTPException(status_code=503, detail="Model discovery unavailable")
    try:
        items = await run_in_threadpool(registry, owner) if callable(registry) else registry
    except Exception as exc:
        logger.warning("Gateway model discovery unavailable (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Model discovery unavailable") from None
    if not isinstance(items, list):
        raise HTTPException(status_code=503, detail="Model discovery unavailable")
    response.headers["Cache-Control"] = "private, no-store"
    return {"models": items}


class TelegramPairingStart(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    session_id: str = Field(min_length=1, max_length=128)


class TelegramPairingConfirm(TelegramPairingStart):
    pairing_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    verification_code: str = Field(pattern=r"^[A-Za-z0-9_-]{12}$")


class TelegramLinkRevoke(TelegramPairingStart):
    chat_id: int = Field(ge=1, le=(1 << 52) - 1)
    linked_session_id: str = Field(min_length=1, max_length=128)
    incarnation_id: str = Field(min_length=1, max_length=128)
    link_id: str = Field(pattern=r"^[a-f0-9]{32}$")


class TelegramNotesReviewStart(TelegramPairingStart):
    approval_id: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")
    chat_id: int = Field(ge=1, le=(1 << 52) - 1)
    link_id: str = Field(pattern=r"^[a-f0-9]{32}$")


def _telegram_browser_context(request: Request, session_id: str, *, write: bool):
    admission, _session = _admit(request, session_id)
    if admission.principal.credential_kind != "browser":
        raise HTTPException(403, "Telegram enrollment requires a signed-in browser owner")
    if write and (
        request.headers.get("origin") != str(request.base_url).rstrip("/")
        or request.headers.get("sec-fetch-site") not in (None, "same-origin")
    ):
        raise HTTPException(403, "Telegram enrollment requires a same-origin request")
    runtime = getattr(request.app.state, "telegram_runtime", None)
    if runtime is None or not runtime.username:
        raise HTTPException(503, "Telegram connector is not active")
    return admission, runtime


@router.get("/telegram/links")
async def telegram_links(request: Request, response: Response, session_id: str) -> dict:
    from src.telegram_enrollment import TelegramEnrollmentDenied

    response.headers["Cache-Control"] = "no-store"
    admission, runtime = _telegram_browser_context(request, session_id, write=False)
    try:
        return {
            **runtime.enrollment.link_overview(admission),
            "notes_reviews_enabled": runtime.notes_reviews is not None,
        }
    except TelegramEnrollmentDenied as exc:
        raise HTTPException(409, str(exc)) from None


@router.post("/telegram/pairing/start", status_code=201)
async def begin_telegram_pairing(body: TelegramPairingStart, request: Request, response: Response) -> dict:
    from src.telegram_enrollment import TelegramEnrollmentDenied

    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    admission, runtime = _telegram_browser_context(request, body.session_id, write=True)
    try:
        offer = runtime.enrollment.begin(admission)
    except TelegramEnrollmentDenied as exc:
        raise HTTPException(409, str(exc)) from None
    return {
        "pairing_id": offer.id, "expires_at": offer.expires_at,
        "start_url": f"https://t.me/{runtime.username}?start={offer.start_code}",
    }


@router.post("/telegram/pairing/confirm")
async def confirm_telegram_pairing(body: TelegramPairingConfirm, request: Request, response: Response) -> dict:
    from src.telegram_enrollment import TelegramEnrollmentDenied

    response.headers["Cache-Control"] = "no-store"
    admission, runtime = _telegram_browser_context(request, body.session_id, write=True)
    try:
        binding = runtime.enrollment.confirm(admission, body.pairing_id, body.verification_code)
    except TelegramEnrollmentDenied as exc:
        raise HTTPException(409, str(exc)) from None
    return {"session_id": binding.session_id, "linked": True}


@router.post("/telegram/link/revoke")
async def revoke_telegram_link(body: TelegramLinkRevoke, request: Request, response: Response) -> dict:
    from src.telegram_enrollment import TelegramEnrollmentDenied

    response.headers["Cache-Control"] = "no-store"
    admission, runtime = _telegram_browser_context(request, body.session_id, write=True)
    try:
        revoked = runtime.enrollment.revoke(
            admission, body.chat_id, expected_session_id=body.linked_session_id,
            expected_incarnation_id=body.incarnation_id, expected_link_id=body.link_id,
        )
    except TelegramEnrollmentDenied as exc:
        raise HTTPException(409, str(exc)) from None
    return {"revoked": revoked}


@router.post("/telegram/notes-review", status_code=201)
async def send_telegram_notes_review(body: TelegramNotesReviewStart, request: Request, response: Response) -> dict:
    from src.telegram_bot_api import TelegramDeliveryError

    response.headers["Cache-Control"] = "no-store"
    admission, runtime = _telegram_browser_context(request, body.session_id, write=True)
    if runtime.notes_reviews is None:
        raise HTTPException(503, "Telegram Notes reviews are not enabled")
    try:
        await runtime.notes_reviews.send_review(admission, body.approval_id, chat_id=body.chat_id, link_id=body.link_id)
    except AdmissionDenied as exc:
        raise HTTPException(exc.status_code, exc.detail) from None
    except TelegramDeliveryError:
        raise HTTPException(502, "Telegram did not confirm delivery of this review") from None
    return {"sent": True}


class AgentProfileBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    documents: dict[str, str] = Field(default_factory=dict, max_length=4)
    make_default: bool = False
    expected_revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


def _profile_configuration_owner(request: Request) -> str:
    owner = _require_owner(request)
    if principal_for_chat_request(request).delegated:
        raise HTTPException(status_code=403, detail="Delegated access cannot manage profile context")
    return owner


@router.get("/agent-profiles")
async def list_agent_profiles(request: Request, response: Response) -> dict:
    from src.agent_profiles import default_store

    response.headers["Cache-Control"] = "no-store"
    return default_store().list(_profile_configuration_owner(request))


@router.get("/agent-profiles/{profile_id}")
async def get_agent_profile(request: Request, response: Response, profile_id: str) -> dict:
    from src.agent_profiles import default_store

    row = default_store().get(_profile_configuration_owner(request), profile_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Agent profile not found")
    response.headers["Cache-Control"] = "no-store"
    return public_profile(row)


@router.put("/agent-profiles/{profile_id}")
async def save_agent_profile(
    request: Request, response: Response, profile_id: str, body: AgentProfileBody,
) -> dict:
    from src.agent_profiles import ProfileConflict, default_store

    owner = _profile_configuration_owner(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        return public_profile(default_store().put(
            owner, profile_id, body.name, body.documents, make_default=body.make_default,
            expected_revision=body.expected_revision,
        ))
    except ProfileConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid agent profile") from exc


@router.delete("/agent-profiles/{profile_id}", status_code=204)
async def delete_agent_profile(
    request: Request, profile_id: str,
    expected_revision: str = Query(pattern=r"^[a-f0-9]{64}$"),
) -> Response:
    from src.agent_profiles import ProfileConflict, ProfileNotFound, default_store
    from src.memory import MemoryStoreUnreadable

    owner = _profile_configuration_owner(request)
    try:
        default_store().delete(owner, profile_id, expected_revision=expected_revision)
    except ProfileNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ProfileConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (MemoryStoreUnreadable, OSError) as exc:
        raise HTTPException(status_code=503, detail="Profile data is temporarily unavailable") from exc
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


class AgentProfileDefaultBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile_id: str | None = Field(pattern=PROFILE_ID_PATTERN)
    expected_profile_id: str | None = Field(pattern=PROFILE_ID_PATTERN)


@router.put("/agent-profile-default")
async def replace_agent_profile_default(
    request: Request, response: Response, body: AgentProfileDefaultBody,
) -> dict:
    from src.agent_profiles import ProfileConflict, ProfileNotFound, default_store

    owner = _profile_configuration_owner(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        return default_store().set_default(
            owner, body.profile_id, expected_profile_id=body.expected_profile_id,
        )
    except ProfileNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ProfileConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc



class AgentProfileMemoryConsent(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    enabled: bool
    expected_revision: str = Field(pattern=r"^[a-f0-9]{64}$")


class AgentProfileMemoryRetention(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    max_age_days: int | None = Field(ge=1, le=MAX_MEMORY_RETENTION_DAYS)
    expected_revision: str = Field(pattern=r"^[a-f0-9]{64}$")


class AgentProfileMemoryEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    text: str = Field(min_length=1, max_length=MAX_PROFILE_MEMORY_CHARS)
    category: str = Field(default="fact", pattern=PROFILE_MEMORY_CATEGORY)
    expected_revision: str = Field(pattern=r"^[a-f0-9]{64}$")


class ProfileMemoryBackupItem(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: str = Field(pattern=r"^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$")
    text: str = Field(min_length=1, max_length=MAX_PROFILE_MEMORY_CHARS, pattern=r"\S")
    category: str = Field(pattern=PROFILE_MEMORY_CATEGORY)
    timestamp: int = Field(ge=0)


class ProfileMemoryBackup(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    format: Literal[PROFILE_MEMORY_FORMAT]
    profile_id: str = Field(pattern=PROFILE_ID_PATTERN)
    enabled: bool
    memories: list[ProfileMemoryBackupItem] = Field(max_length=MAX_PROFILE_MEMORIES)


class AgentProfileMemoryRestore(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    expected_revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    backup: ProfileMemoryBackup


def _profile_memory_operation(request: Request, operation):
    from src.agent_profiles import ProfileConflict, ProfileNotFound, default_store
    from src.memory import MemoryStoreUnreadable
    from src.profile_memory import ProfileMemoryStore

    owner = _profile_configuration_owner(request)
    profiles = default_store()
    try:
        return operation(profiles, ProfileMemoryStore(profiles), owner)
    except ProfileNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ProfileConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (MemoryStoreUnreadable, OSError) as exc:
        raise HTTPException(status_code=503, detail="Profile data is temporarily unavailable") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid profile memory") from exc


@router.put("/agent-profiles/{profile_id}/memory-consent")
async def set_profile_memory_consent(
    request: Request, response: Response, profile_id: str, body: AgentProfileMemoryConsent,
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    row = _profile_memory_operation(request, lambda profiles, _memory, owner: profiles.set_memory_enabled(
        owner, profile_id, enabled=body.enabled, expected_revision=body.expected_revision,
    ))
    return {"enabled": bool(row.get("memory_enabled")), "revision": row["revision"]}


@router.put("/agent-profiles/{profile_id}/memory-retention")
async def set_profile_memory_retention(
    request: Request, response: Response, profile_id: str, body: AgentProfileMemoryRetention,
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    row = _profile_memory_operation(request, lambda profiles, _memory, owner: profiles.set_memory_retention(
        owner, profile_id, max_age_days=body.max_age_days, expected_revision=body.expected_revision,
    ))
    return {"max_age_days": row.get("memory_max_age_days"), "revision": row["revision"]}


@router.get("/agent-profiles/{profile_id}/memories")
async def export_profile_memories(request: Request, response: Response, profile_id: str) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return _profile_memory_operation(request, lambda _profiles, memory, owner: memory.export(owner, profile_id))


@router.post("/agent-profiles/{profile_id}/memories", status_code=201)
async def add_profile_memory(
    request: Request, response: Response, profile_id: str, body: AgentProfileMemoryEntry,
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return _profile_memory_operation(request, lambda _profiles, memory, owner: memory.remember(
        owner, profile_id, text=body.text, category=body.category, expected_revision=body.expected_revision,
    ))


@router.post("/agent-profiles/{profile_id}/memories/restore")
async def restore_profile_memories(
    request: Request, response: Response, profile_id: str, body: AgentProfileMemoryRestore,
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    # The URL and principal select the destination. Backup metadata does
    # not set consent, change ownership, or move records from the source.
    return _profile_memory_operation(request, lambda _profiles, memory, owner: memory.restore(
        owner, profile_id, [item.model_dump() for item in body.backup.memories],
        expected_revision=body.expected_revision,
    ))


@router.delete("/agent-profiles/{profile_id}/memories/{memory_id}", status_code=204)
async def forget_profile_memory(
    request: Request, profile_id: str, memory_id: str,
    expected_revision: str | None = Query(default=None, pattern=r"^[a-f0-9]{64}$"),
) -> Response:
    _profile_memory_operation(request, lambda _profiles, memory, owner: memory.forget(
        owner, profile_id, memory_id, expected_revision=expected_revision,
    ))
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.get("/agents")
async def discovery_agents(request: Request) -> dict:
    """Advertised agent surface; discovery never grants execution rights."""
    _require_owner(request)
    return {"agents": [{"id": "chat", "modes": ["chat", "agent"]}]}


@router.get("/tools")
async def discovery_tools(request: Request) -> dict:
    """Advertised tool names; discovery never grants execution rights."""
    _require_owner(request)
    tools = getattr(request.app.state, "tool_discovery", None) or []
    return {"tools": tools}


# ---------------------------------------------------------------------------
# SSE helpers
# ---------------------------------------------------------------------------

async def _replay_records(records: Any, turn_id: str, owner: str, after_seq: int, limit: int | None = None):
    try:
        for item in records.iter_events(
            turn_id=turn_id, owner=owner, after_sequence=after_seq, limit=limit,
        ):
            if item["kind"] == "turn.completed" and "assistant_receipt" in item["payload"]:
                # Internal row reference for saved-view; not part of public SSE.
                payload = dict(item["payload"])
                payload.pop("assistant_receipt")
                item = {**item, "payload": payload}
            yield f'data: {json.dumps(item, separators=(",", ":"))}\n\n'
        yield "data: [DONE]\n\n"
    except TurnRecordError:
        yield 'event: error\ndata: {"status":404}\n\n'


async def _replay_run_buffer(run: Any, after_seq: int, limit: int | None = None):
    sent = 0
    for event in getattr(run, "buffer", None) or ():
        if getattr(event, "sequence", 0) <= after_seq:
            continue
        if limit is not None and sent >= limit:
            break
        sent += 1
        yield (
            'data: ' + json.dumps({
                "sequence": event.sequence,
                "kind": event.type,
                "payload": getattr(event, "payload", {}),
            }, separators=(",", ":")) + '\n\n'
        )
    yield "data: [DONE]\n\n"
