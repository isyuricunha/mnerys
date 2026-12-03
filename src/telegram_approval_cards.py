"""One-use opaque Telegram controls for a browser-reviewed Notes action.

This repository resolves an authenticated button into an exact decision
proof. It never executes tools, widens session authority or sends content.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from hashlib import sha256
import re
import secrets
import time

from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError

from core.database import Session, TelegramApprovalCard, TelegramSessionLink
from src.gateway_admission import AdmittedSession, AdmissionDenied, require_admitted_session
from src.telegram_bot_api import TelegramMessageReceipt, require_telegram_message_receipt
from src.telegram_ingress import TELEGRAM_MAX_ID, TelegramInbound, require_telegram_inbound
from src.tool_approvals import PendingToolApproval, ToolApprovalStore


_CODE = re.compile(r"[A-Za-z0-9_-]{43}")
_DECISION_PROOF = object()
_TTL = 120


@dataclass(frozen=True)
class TelegramApprovalOffer:
    id: str
    allow_code: str = field(repr=False)
    deny_code: str = field(repr=False)
    expires_at: int


@dataclass(frozen=True)
class ExactTelegramDecision:
    owner: str
    session_id: str
    incarnation_id: str
    approval_id: str
    digest: str
    origin_turn_id: str
    choice: str
    expires_at: int
    _proof: object = field(default=None, repr=False, compare=False)


def _decision_signature(value: ExactTelegramDecision) -> tuple:
    return (
        _DECISION_PROOF, value.owner, value.session_id, value.incarnation_id, value.approval_id,
        value.digest, value.origin_turn_id, value.choice, value.expires_at,
    )


def require_exact_telegram_decision(value: ExactTelegramDecision) -> None:
    if not isinstance(value, ExactTelegramDecision) or value._proof != _decision_signature(value):
        raise AdmissionDenied(403, "A verified exact Telegram decision is required")


def _code_digest(value: str) -> str:
    return sha256(value.encode("ascii")).hexdigest()


def _is_supported_note(pending: PendingToolApproval | None) -> bool:
    return bool(
        isinstance(pending, PendingToolApproval)
        and pending.origin_profile == "notes_v1"
        and pending.tool_name == "manage_notes"
    )


class SqlTelegramApprovalCards:
    def __init__(self, sessions: Callable, bot_id: int, approval_store: ToolApprovalStore, *, clock=time.time):
        if type(bot_id) is not int or not 1 <= bot_id <= TELEGRAM_MAX_ID or not isinstance(approval_store, ToolApprovalStore):
            raise ValueError("A verified bot and trusted approval store are required")
        self._sessions, self._bot, self._approvals, self._clock = sessions, bot_id, approval_store, clock

    def reserve(self, admission: AdmittedSession, approval_id: str, *, chat_id: int, link_id: str) -> TelegramApprovalOffer:
        """User chooses to export one already reviewed browser approval."""
        session_id = require_admitted_session(admission)
        if admission.principal.credential_kind != "browser":
            raise AdmissionDenied(403, "Only the browser owner can transfer an exact approval")
        pending = self._approvals.peek(approval_id)
        owner = admission.principal.owner_id
        if (
            not owner or not _is_supported_note(pending) or pending.session_id != session_id
            or pending.owner != owner.strip().casefold()
        ):
            raise AdmissionDenied(409, "This approval is not eligible for Telegram review")
        now = int(self._clock())
        expires = min(int(pending.expires_at), now + _TTL)
        if expires <= now:
            raise AdmissionDenied(409, "This approval has expired")

        card_id, allow, deny = secrets.token_hex(16), secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        try:
            with self._sessions.begin() as db:
                row = db.get(Session, session_id)
                link = self._load_link(db, chat_id, link_id)
                if (
                    row is None or row.owner != owner or not row.incarnation_id or link.owner != owner
                    or link.session_id != session_id or link.incarnation_id != row.incarnation_id
                ):
                    raise AdmissionDenied(403, "The approved session does not match this Telegram link")
                db.add(TelegramApprovalCard(
                    id=card_id, bot_id=self._bot, chat_id=chat_id, link_id=link_id, owner=owner,
                    session_id=session_id, incarnation_id=row.incarnation_id, approval_id=pending.approval_id,
                    operation_digest=pending.digest, origin_turn_id=pending.origin_run_id,
                    allow_digest=_code_digest(allow), deny_digest=_code_digest(deny), expires_at=expires,
                ))
        except IntegrityError:
            raise AdmissionDenied(409, "This approval already has a Telegram review") from None
        return TelegramApprovalOffer(card_id, allow, deny, expires)

    def _load_link(self, db, chat_id: int, link_id: str) -> TelegramSessionLink:
        if type(chat_id) is not int or not 1 <= chat_id <= TELEGRAM_MAX_ID:
            raise AdmissionDenied(403, "A current private Telegram link is required")
        link = db.get(TelegramSessionLink, (self._bot, chat_id, chat_id, 0))
        if link is None or link.link_id != link_id:
            raise AdmissionDenied(403, "A current private Telegram link is required")
        return link

    def bind_receipt(self, card_id: str, receipt: TelegramMessageReceipt) -> None:
        require_telegram_message_receipt(receipt)
        if receipt.bot_id != self._bot or receipt.thread_id is not None or receipt.review_id != card_id:
            raise AdmissionDenied(403, "Telegram did not confirm a matching private card")
        now = int(self._clock())
        with self._sessions.begin() as db:
            changed = db.query(TelegramApprovalCard).filter(
                TelegramApprovalCard.id == card_id, TelegramApprovalCard.bot_id == self._bot,
                TelegramApprovalCard.chat_id == receipt.chat_id, TelegramApprovalCard.message_id.is_(None),
                TelegramApprovalCard.consumed_at.is_(None), TelegramApprovalCard.expires_at > now,
            ).update({"message_id": receipt.message_id}, synchronize_session=False)
            if changed != 1:
                raise AdmissionDenied(409, "Telegram review card cannot be confirmed")

    def consume(self, callback: TelegramInbound) -> ExactTelegramDecision:
        require_telegram_inbound(callback)
        if (
            callback.kind != "callback" or callback.bot_id != self._bot
            or callback.sender_id != callback.chat_id or callback.thread_id is not None
            or _CODE.fullmatch(callback.content) is None
        ):
            raise AdmissionDenied(403, "This is not a verified private Telegram approval callback")
        now, digest = int(self._clock()), _code_digest(callback.content)
        with self._sessions.begin() as db:
            row = db.query(TelegramApprovalCard).filter(
                TelegramApprovalCard.bot_id == self._bot,
                or_(TelegramApprovalCard.allow_digest == digest, TelegramApprovalCard.deny_digest == digest),
            ).one_or_none()
            if (
                row is None or row.chat_id != callback.chat_id or row.message_id != callback.message_id
                or row.link_id != callback.binding.link_id or row.consumed_at is not None or row.expires_at <= now
            ):
                raise AdmissionDenied(409, "Telegram review is unavailable or expired")
            link = self._load_link(db, row.chat_id, row.link_id)
            session = db.get(Session, row.session_id)
            if (
                session is None or session.owner != row.owner or session.incarnation_id != row.incarnation_id
                or link.owner != row.owner or link.session_id != row.session_id or link.incarnation_id != row.incarnation_id
                or callback.binding.owner_id != row.owner or callback.binding.session_id != row.session_id
                or callback.binding.incarnation_id != row.incarnation_id
            ):
                raise AdmissionDenied(409, "Telegram review no longer matches the current session")
            pending = self._approvals.peek(row.approval_id)
            if (
                not _is_supported_note(pending) or pending.digest != row.operation_digest
                or pending.owner != row.owner.strip().casefold() or pending.session_id != row.session_id
                or pending.origin_run_id != row.origin_turn_id
            ):
                raise AdmissionDenied(409, "The reviewed Notes action is no longer pending")
            changed = db.query(TelegramApprovalCard).filter(
                TelegramApprovalCard.id == row.id, TelegramApprovalCard.consumed_at.is_(None),
                TelegramApprovalCard.expires_at > now,
            ).update({"consumed_at": now}, synchronize_session=False)
            if changed != 1:
                raise AdmissionDenied(409, "Telegram review is unavailable or expired")
            result = ExactTelegramDecision(
                row.owner, row.session_id, row.incarnation_id, row.approval_id, row.operation_digest,
                row.origin_turn_id, "allow_once" if row.allow_digest == digest else "deny", row.expires_at,
            )
            object.__setattr__(result, "_proof", _decision_signature(result))
        return result
