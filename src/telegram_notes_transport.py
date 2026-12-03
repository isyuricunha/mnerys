"""Owner-initiated, opt-in delivery of exact native Notes review controls."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
from typing import Any

from src.gateway_admission import (
    AdmittedSession, AdmissionDenied, GatewayAdmission, Principal, SessionOwnership, require_admitted_session,
)
from src.telegram_approval_cards import SqlTelegramApprovalCards
from src.telegram_bot_api import TelegramBotApi, TelegramDeliveryError
from src.telegram_gateway import require_telegram_chat_limits
from src.telegram_ingress import TelegramInbound
from src.tool_approvals import ToolApprovalStore


logger = logging.getLogger(__name__)


class TelegramNotesTransport:
    def __init__(self, services: Any, sessions: Callable, load_session: Callable, api: TelegramBotApi):
        if not isinstance(getattr(services, "tool_approval_store", None), ToolApprovalStore):
            raise ValueError("A trusted Notes approval store is required")
        self._services, self._load, self._api = services, load_session, api
        self._store = services.tool_approval_store
        self.cards = SqlTelegramApprovalCards(sessions, api.bot_id, self._store)

    def _prepare(self, owner: str, session_id: str, *, resolve_auth: bool) -> tuple:
        from routes.gateway_notes_adapter import server_notes_decision_fence, server_notes_event_journal
        from routes.chat_helpers import resolve_session_auth
        from routes.chat_routes import _active_streams, _clear_orphaned_session_endpoint
        from src import agent_runs
        from src.settings import get_setting

        try:
            session = self._load(session_id)
        except KeyError:
            session = None
        if (
            session is None or session.id != session_id or session.owner != owner
            or not getattr(session, "incarnation_id", None) or getattr(session, "incognito", False)
            or getattr(session, "cwd", None)
        ):
            raise AdmissionDenied(403, "A current linked Notes conversation is required")
        if agent_runs.is_active(session_id) or session_id in _active_streams:
            raise AdmissionDenied(409, "This Notes conversation is already active")
        privileges = require_telegram_chat_limits(self._services, owner, session)
        if not privileges.get("can_use_agent", True):
            raise AdmissionDenied(403, "Notes decisions are disabled for this account")
        disabled = get_setting("disabled_tools", [])
        if type(disabled) not in (list, tuple) or any(type(name) is not str for name in disabled) or "manage_notes" in disabled:
            raise AdmissionDenied(403, "Native Notes are disabled by policy")
        if _clear_orphaned_session_endpoint(session, owner=owner):
            raise AdmissionDenied(409, "The selected model endpoint no longer exists")
        if resolve_auth:
            resolve_session_auth(session, session_id, owner=owner)
        try:
            fence, journal = server_notes_decision_fence(), server_notes_event_journal()
        except Exception:
            raise AdmissionDenied(503, "The Notes decision ledger is unavailable") from None
        return session, privileges, tuple(disabled), fence, journal

    async def send_review(self, admission: AdmittedSession, approval_id: str, *, chat_id: int, link_id: str) -> None:
        """Send a generic card only when the checked browser owner chose it."""
        from routes.gateway_notes_adapter import require_pending_notes_fence
        from src.gateway_web_approval_cards import read_admitted_pending_review

        require_admitted_session(admission)
        if admission.principal.credential_kind != "browser":
            raise AdmissionDenied(403, "The browser owner must initiate Telegram review")
        owner = admission.principal.owner_id
        session, _, _, fence, _ = self._prepare(owner, admission.session_id, resolve_auth=False)
        read_admitted_pending_review(admission, session, self._store, approval_id, context_owner=owner)
        require_pending_notes_fence(
            owner=owner, session=session, approval_id=approval_id, approval_store=self._store, decision_fence=fence,
        )
        offer = self.cards.reserve(admission, approval_id, chat_id=chat_id, link_id=link_id)
        receipt = await asyncio.to_thread(
            self._api.send_notes_approval_card, chat_id,
            allow_code=offer.allow_code, deny_code=offer.deny_code, review_id=offer.id,
        )
        self.cards.bind_receipt(offer.id, receipt)

    async def handle_callback(self, update: TelegramInbound) -> None:
        from routes.chat_helpers import append_interrupted_assistant_response, save_assistant_response
        from routes.gateway_notes_adapter import start_restricted_notes_web_response
        from src.gateway_turn_composer import ToolApprovalTurnRequest
        from src.telegram_ingress import require_telegram_inbound

        require_telegram_inbound(update)
        if update.kind != "callback":
            return
        from routes.chat_routes import _active_streams
        from src import agent_runs

        status = "Unavailable"
        try:
            if agent_runs.is_active(update.binding.session_id) or update.binding.session_id in _active_streams:
                raise AdmissionDenied(409, "This Notes conversation is already active")
            # Unrecognized button data must not trigger endpoint or provider
            # authentication lookups. Begin only after the exact card claim.
            proof = self.cards.consume(update)
            owner = proof.owner
            session, privileges, disabled, fence, journal = self._prepare(owner, proof.session_id, resolve_auth=True)
            admission = GatewayAdmission().admit(
                Principal(owner, "telegram", frozenset({"chat"})), session.id,
                lambda _: SessionOwnership(session.owner),
            )
            start_restricted_notes_web_response(
                gateway=self._services.gateway_turns, admission=admission, session=session,
                request=ToolApprovalTurnRequest(proof.approval_id, proof.choice),
                session_manager=self._services.session_manager, chat_handler=self._services.chat_handler,
                chat_processor=self._services.chat_processor, privileges=privileges, global_disabled_tools=disabled,
                assistant_writer=save_assistant_response, interrupted_writer=append_interrupted_assistant_response,
                approval_store=self._store, decision_fence=fence, event_journal=journal, telegram_decision=proof,
            )
            # Only receipt of the click is acknowledged. The shared detached
            # Gate owns actual execution and the result remains inside Mnerys.
            status = "Decision received"
        except AdmissionDenied:
            pass
        except Exception as exc:
            logger.warning("Telegram Notes continuation unavailable (%s)", type(exc).__name__)
        try:
            await asyncio.to_thread(self._api.answer_callback, update.callback_id, status)
        except (TelegramDeliveryError, ValueError):
            # A stale provider acknowledgement must not run the action again.
            pass
