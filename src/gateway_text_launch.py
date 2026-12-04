"""Transport-neutral startup for an admitted detached Gateway text turn."""
from __future__ import annotations

from collections.abc import AsyncIterator, Callable
import logging
from typing import Any
import uuid

from src import agent_runs
from src.gateway_admission import AdmissionDenied, AdmittedSession, require_active_input_session
from src.gateway_agent_profile_context import AdmittedProfileContext
from src.gateway_context_admission import owner_for_admitted_context
from src.gateway_turn_composer import TextTurnRequest, TrustedTextTurnSettings
from src.gateway_turn_records import TurnAlreadyAdmitted, TurnRecordError


logger = logging.getLogger(__name__)


class GatewaySessionBusy(AdmissionDenied):
    def __init__(self):
        super().__init__(409, "The linked session already has an active turn")


async def _finalize_on_terminal(
    events: AsyncIterator[Any], turn_id: str, owner: str, records: Any,
) -> AsyncIterator[Any]:
    """Forward events and finalize the durable record on the terminal state.

    The detached run owns the in-process lifecycle; the durable record
    mirrors only the authentic terminal event seen on the stream, never the
    mutable outcome snapshot. Finalization is best-effort: a writer failure
    is logged, never raised into the stream.
    """
    terminal_status: str | None = None

    def _record_terminal() -> None:
        status = terminal_status or "cancelled"
        try:
            records.finalize_turn(turn_id=turn_id, owner=owner, status=status)
        except TurnRecordError as exc:
            logger.warning(
                "Turn finalization skipped for %s: %s", turn_id, exc,
            )

    async for event in events:
        kind = getattr(event, "type", None) or getattr(event, "kind", None)
        kind = str(kind or "").replace("_", "").replace(".", "")
        if kind in {"turncompleted", "turncompletedwithapproval"}:
            terminal_status = "completed"
        elif kind in {"turnfailed", "turnaborted"}:
            terminal_status = "failed"
        elif kind in {"turncancelled", "cancelled"}:
            terminal_status = "cancelled"
        elif kind in {"turnapprovalrequired", "approvalrequired"}:
            terminal_status = "awaiting_approval"
        yield event
    _record_terminal()


def require_idle_transport_session(session_id: str) -> None:
    # The ordinary run manager may supersede a preceding turn. Remote
    # transports must not interrupt an already active Web or CLI turn.
    from routes.chat_routes import _active_streams

    if agent_runs.is_active(session_id) or session_id in _active_streams:
        raise GatewaySessionBusy()


def read_exact_transport_replay(
    records: Any, *, owner: str, session_id: str, incarnation_id: str,
    turn_id: str, idempotency_key: str,
) -> dict | None:
    previous = records.read_turn(turn_id=turn_id, owner=owner)
    if previous is None:
        return None
    if (
        previous["session_id"] != session_id or previous["incarnation_id"] != incarnation_id
        or previous["idempotency_key"] != idempotency_key
    ):
        raise AdmissionDenied(409, "This transport update can no longer be delivered")
    return {"turn_id": turn_id, "session_id": session_id, "status": previous["status"], "replayed": True}


def start_admitted_text_turn(
    services: Any, admission: AdmittedSession, session: Any, message: str, *,
    mode: str = "chat", idempotency_key: str | None = None,
    profile_context: AdmittedProfileContext | None = None,
    replay_turn_id: str | None = None,
    project_new: Callable[[Any], None] | None = None,
    attachment_ids: tuple[str, ...] = (),
    image_attachment_id: str | None = None,
) -> dict:
    """Reserve one canonical record, then start the existing typed composer.

    Only an internal transport with a durable stable turn ID opts into replay
    retrieval. Ordinary HTTP callers retain their existing conflict semantics.
    """
    from routes.chat_helpers import LegacyChatContextPorts

    session_id = admission.session_id
    owner = owner_for_admitted_context(admission, session, session_id)
    if not owner:
        raise AdmissionDenied(403, "An authenticated owner is required to start a turn")
    require_active_input_session(session)
    if getattr(session, "incognito", False):
        raise AdmissionDenied(403, "Incognito sessions are not gateway-turn eligible")
    records = getattr(services, "gateway_turn_records", None)
    incarnation_id = getattr(session, "incarnation_id", None) or ""
    if attachment_ids and getattr(services, "text_persistence", None) is None:
        raise AdmissionDenied(503, "Attachments require the trusted persisted text writer")
    if replay_turn_id is not None and (records is None or not incarnation_id or not idempotency_key):
        raise AdmissionDenied(503, "Replay-safe delivery requires durable turn records")
    turn_id = replay_turn_id or (
        uuid.uuid5(uuid.NAMESPACE_URL, f"mnerys:turn:{owner}:{idempotency_key}").hex
        if records is not None and idempotency_key is not None else uuid.uuid4().hex
    )

    def existing_turn() -> dict | None:
        return read_exact_transport_replay(
            records, owner=owner, session_id=session_id, incarnation_id=incarnation_id,
            turn_id=turn_id, idempotency_key=idempotency_key,
        )

    if replay_turn_id is not None:
        previous = existing_turn()
        if previous is not None:
            return previous
        require_idle_transport_session(session_id)

    ports = getattr(services, "chat_context_ports", None)
    if not callable(getattr(ports, "extract_preset", None)):
        ports = LegacyChatContextPorts()
    if attachment_ids:
        from src.gateway_attachment_context import resolve_admitted_attachments, validate_text_attachment_ids

        if mode != "chat":
            raise AdmissionDenied(422, "Text attachments are available only in read-only chat mode")
        resolve_admitted_attachments(
            attachment_ids=validate_text_attachment_ids(attachment_ids), owner=owner,
            upload_handler=getattr(services.chat_handler, "upload_handler", None), ports=ports,
        )

    image = None
    if image_attachment_id is not None:
        from src.gateway_attachment_context import validate_text_attachment_ids
        from src.gateway_image_input import prepare_gateway_image

        if attachment_ids or mode != "chat" or profile_context is not None:
            raise AdmissionDenied(422, "Use one image in a read-only chat without another attachment or private profile")
        if getattr(services, "text_persistence", None) is None:
            raise AdmissionDenied(503, "Images require the trusted persisted chat writer")
        require_idle_transport_session(session_id)
        validate_text_attachment_ids((image_attachment_id,))
        image = prepare_gateway_image(
            admission, session, image_attachment_id,
            upload_handler=getattr(services.chat_handler, "upload_handler", None), ports=ports,
        )

    if records is not None:
        try:
            records.open_turn(
                owner=owner, session_id=session_id, incarnation_id=incarnation_id,
                turn_id=turn_id, idempotency_key=idempotency_key, reject_existing=True,
                **({"project_new": project_new} if project_new is not None else {}),
            )
        except TurnAlreadyAdmitted:
            if replay_turn_id is None:
                raise
            previous = existing_turn()
            if previous is None:
                raise AdmissionDenied(409, "This transport update can no longer be delivered") from None
            return previous

    delivered = services.gateway_turns.open_composed_text_events(
        admission, session, context_owner=owner, request=TextTurnRequest(message, attachment_ids=attachment_ids, sealed_image=image),
        ports=ports, chat_handler=services.chat_handler, chat_processor=services.chat_processor,
        settings=TrustedTextTurnSettings(
            interaction_mode=mode, profile_context=profile_context, recall_profile_memory=True,
            persist_verified_text_attachments=bool(attachment_ids),
        ),
        client_rendering=False, records=records, turn_id=turn_id,
        persistence=getattr(services, "text_persistence", None),
    )
    events = delivered.events
    if records is not None:
        events = _finalize_on_terminal(events, turn_id, owner, records)
    stream = services.turn_service.start_detached_typed(
        session_id, events, delivered.outcome, run_id=turn_id,
    )
    return {"turn_id": stream.run_id, "session_id": session_id, "status": "running"}
