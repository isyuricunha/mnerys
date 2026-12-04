"""Owner-verified pairing for one Telegram bot and a canonical session.

No Telegram transport or Gateway turn is started by this store. The bot ID
and webhook secret must come from the verified server installation, never
from Telegram payload or browser/client fields.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from hashlib import sha256
from hmac import compare_digest
import re
import secrets
import time

from sqlalchemy.exc import IntegrityError

from core.database import Session, TelegramEnrollment, TelegramSessionLink
from src.gateway_admission import AdmittedSession, require_admitted_session
from src.telegram_ingress import (
    TELEGRAM_MAX_ID, TelegramBinding, TelegramPairingClaim, require_telegram_pairing_claim,
)


_PAIRING_TTL = 300
_MAX_ACTIVE_OFFERS_PER_OWNER = 8
_ID_FORMAT = re.compile(r"[a-f0-9]{32}")
_CONFIRM_FORMAT = re.compile(r"[A-Za-z0-9_-]{12}")


class TelegramEnrollmentDenied(ValueError):
    """This request could not complete or access the private pairing."""


@dataclass(frozen=True)
class TelegramPairingOffer:
    id: str
    start_code: str = field(repr=False)
    expires_at: int


@dataclass(frozen=True)
class TelegramPendingConfirmation:
    verification_code: str = field(repr=False)


class SqlTelegramEnrollment:
    def __init__(self, session_factory: Callable, bot_id: int, *, clock=None, owner_active=None):
        if type(bot_id) is not int or not 1 <= bot_id <= TELEGRAM_MAX_ID:
            raise ValueError("A verified numeric Telegram bot identity is required")
        self._sessions = session_factory
        self._bot = bot_id
        self._clock = clock if clock is not None else time.time
        self._owner_active = owner_active

    @property
    def bot_id(self) -> int:
        return self._bot

    @staticmethod
    def _owner_session(db, proof: AdmittedSession) -> Session:
        session_id = require_admitted_session(proof)
        actor = proof.principal
        if actor.credential_kind != "browser" or not actor.owner_id:
            raise TelegramEnrollmentDenied("Owner browser confirmation is required")
        session = db.get(Session, session_id)
        if session is None or session.owner != actor.owner_id or not session.incarnation_id:
            raise TelegramEnrollmentDenied("A current persisted owner session is required")
        return session

    @staticmethod
    def _digest(value: str) -> str:
        return sha256(value.encode("ascii")).hexdigest()

    def begin(self, owner_proof: AdmittedSession) -> TelegramPairingOffer:
        now = int(self._clock())
        code = secrets.token_urlsafe(32)
        receipt = secrets.token_hex(16)
        with self._sessions.begin() as db:
            session = self._owner_session(db, owner_proof)
            if session.archived is True:
                raise TelegramEnrollmentDenied("Restore the conversation before pairing Telegram")
            offers = db.query(TelegramEnrollment).filter(
                TelegramEnrollment.bot_id == self._bot, TelegramEnrollment.owner == session.owner,
            )
            offers.filter(TelegramEnrollment.expires_at <= now).delete(synchronize_session=False)
            if offers.count() >= _MAX_ACTIVE_OFFERS_PER_OWNER:
                raise TelegramEnrollmentDenied("Too many active Telegram pairing requests")
            db.add(TelegramEnrollment(
                id=receipt, bot_id=self._bot, owner=session.owner,
                session_id=session.id, incarnation_id=session.incarnation_id,
                claim_digest=self._digest(code), expires_at=now + _PAIRING_TTL,
            ))
        return TelegramPairingOffer(receipt, code, now + _PAIRING_TTL)

    def claim(self, claim: TelegramPairingClaim) -> TelegramPendingConfirmation:
        require_telegram_pairing_claim(claim)
        if claim.bot_id != self._bot:
            raise TelegramEnrollmentDenied("Telegram pairing is unavailable or expired")
        now = int(self._clock())
        verifier = secrets.token_urlsafe(9)
        with self._sessions.begin() as db:
            # Compare-and-swap, including expiration and previous use. Even
            # concurrent webhooks cannot exchange one code twice.
            updated = db.query(TelegramEnrollment).filter(
                TelegramEnrollment.bot_id == self._bot,
                TelegramEnrollment.claim_digest == self._digest(claim.code),
                TelegramEnrollment.expires_at > now,
                TelegramEnrollment.sender_id.is_(None),
                db.query(Session.id).filter(
                    Session.id == TelegramEnrollment.session_id,
                    Session.owner == TelegramEnrollment.owner,
                    Session.incarnation_id == TelegramEnrollment.incarnation_id,
                    Session.archived.is_not(True),
                ).exists(),
            ).update({
                TelegramEnrollment.sender_id: claim.sender_id,
                TelegramEnrollment.confirmation_digest: self._digest(verifier),
            }, synchronize_session=False)
            if updated != 1:
                raise TelegramEnrollmentDenied("Telegram pairing is unavailable or expired")
        # A future transport delivers this only to the claiming private chat.
        return TelegramPendingConfirmation(verifier)

    def confirm(self, owner_proof: AdmittedSession, receipt: str, verification_code: str) -> TelegramBinding:
        if (
            not isinstance(receipt, str) or not _ID_FORMAT.fullmatch(receipt)
            or not isinstance(verification_code, str) or not _CONFIRM_FORMAT.fullmatch(verification_code)
        ):
            raise TelegramEnrollmentDenied("Telegram pairing could not be confirmed")
        now = int(self._clock())
        try:
            with self._sessions.begin() as db:
                session = self._owner_session(db, owner_proof)
                row = db.get(TelegramEnrollment, receipt)
                if (
                    session.archived is True or row is None or row.bot_id != self._bot or row.owner != session.owner
                    or row.session_id != session.id or row.incarnation_id != session.incarnation_id
                    or row.expires_at <= now or row.sender_id is None or row.confirmation_digest is None
                    or not compare_digest(row.confirmation_digest, self._digest(verification_code))
                ):
                    raise TelegramEnrollmentDenied("Telegram pairing could not be confirmed")
                key = (self._bot, row.sender_id, row.sender_id, 0)
                prior = db.get(TelegramSessionLink, key)
                if prior is not None:
                    # Even a stale link needs explicit revocation; it never
                    # becomes an opportunity for another owner to take over.
                    raise TelegramEnrollmentDenied("This Telegram chat needs to be unlinked before pairing")
                link_id = secrets.token_hex(16)
                db.add(TelegramSessionLink(
                    bot_id=self._bot, sender_id=row.sender_id, chat_id=row.sender_id,
                    thread_key=0, owner=session.owner, session_id=session.id, incarnation_id=session.incarnation_id,
                    linked_at=now, link_id=link_id,
                ))
                if db.query(TelegramEnrollment).filter(
                    TelegramEnrollment.id == receipt,
                    TelegramEnrollment.confirmation_digest == row.confirmation_digest,
                    TelegramEnrollment.expires_at > now,
                ).delete(synchronize_session=False) != 1:
                    raise TelegramEnrollmentDenied("Telegram pairing could not be confirmed")
                result = TelegramBinding(session.owner, session.id, session.incarnation_id, now, link_id)
        except IntegrityError:
            raise TelegramEnrollmentDenied("Telegram pairing could not be confirmed") from None
        return result

    @staticmethod
    def _link_state(db, row: TelegramSessionLink) -> str:
        session = db.get(Session, row.session_id)
        if (session is None or session.owner != row.owner
                or session.incarnation_id != row.incarnation_id):
            return "inactive"
        return "archived" if session.archived is True else "active"

    def _lookup_link(
        self, key: tuple[int, int, int | None], *, include_archived: bool = False,
    ) -> tuple[TelegramBinding, str] | None:
        sender, chat, topic = key
        if (
            type(sender) is not int or not 1 <= sender <= TELEGRAM_MAX_ID
            or type(chat) is not int or not -TELEGRAM_MAX_ID <= chat <= TELEGRAM_MAX_ID or chat == 0
            or (topic is not None and (type(topic) is not int or not 1 <= topic <= TELEGRAM_MAX_ID))
        ):
            return None
        with self._sessions() as db:
            row = db.get(TelegramSessionLink, (self._bot, sender, chat, topic or 0))
            if row is None:
                return None
            state = self._link_state(db, row)
            if state != "active" and not (include_archived and state == "archived"):
                return None
            if self._owner_active is not None and not self._owner_active(row.owner):
                return None
            binding = TelegramBinding(row.owner, row.session_id, row.incarnation_id, row.linked_at, row.link_id)
            return binding, state

    def get(self, key: tuple[int, int, int | None]) -> TelegramBinding | None:
        current = self._lookup_link(key)
        return current[0] if current else None

    def read_private_link_status(self, key: tuple[int, int, int | None]) -> tuple[TelegramBinding, str] | None:
        """Inspect the exact private route without admitting archived input."""
        sender, chat, topic = key
        if sender != chat or topic is not None:
            return None
        return self._lookup_link(key, include_archived=True)

    def private_status_binding(self, key: tuple[int, int, int | None]) -> TelegramBinding | None:
        current = self.read_private_link_status(key)
        return current[0] if current else None

    def list_links(self, owner_proof: AdmittedSession) -> list[dict]:
        return self.link_overview(owner_proof)["links"]

    def link_overview(self, owner_proof: AdmittedSession) -> dict:
        """Describe the existing routes without touching or re-enabling them."""
        with self._sessions() as db:
            session = self._owner_session(db, owner_proof)
            rows = db.query(TelegramSessionLink).filter(
                TelegramSessionLink.bot_id == self._bot, TelegramSessionLink.owner == session.owner,
                TelegramSessionLink.thread_key == 0, TelegramSessionLink.sender_id == TelegramSessionLink.chat_id,
            ).order_by(TelegramSessionLink.chat_id).all()
            links = []
            for row in rows:
                state = self._link_state(db, row)
                links.append({
                    "chat_id": row.chat_id, "session_id": row.session_id, "incarnation_id": row.incarnation_id,
                    "link_id": row.link_id, "active": state == "active", "state": state,
                })
            return {"links": links, "pairing_allowed": session.archived is not True}

    def revoke(
        self, owner_proof: AdmittedSession, sender: int, *,
        expected_session_id: str, expected_incarnation_id: str, expected_link_id: str,
    ) -> bool:
        if type(sender) is not int or not 1 <= sender <= TELEGRAM_MAX_ID:
            return False
        with self._sessions.begin() as db:
            # An authenticated owner may revoke their own stale link using
            # another valid session. Other owners cannot clear it by pairing.
            session = self._owner_session(db, owner_proof)
            removed = db.query(TelegramSessionLink).filter(
                TelegramSessionLink.bot_id == self._bot, TelegramSessionLink.sender_id == sender,
                TelegramSessionLink.chat_id == sender, TelegramSessionLink.thread_key == 0,
                TelegramSessionLink.owner == session.owner,
                TelegramSessionLink.session_id == expected_session_id,
                TelegramSessionLink.incarnation_id == expected_incarnation_id,
                TelegramSessionLink.link_id == expected_link_id,
            ).delete(synchronize_session=False)
            if removed != 1:
                return False
            # The exact unlink and invalidation commit together. A stale
            # unlink must not clear any pairing confirmations for a new link.
            db.query(TelegramEnrollment).filter(
                TelegramEnrollment.bot_id == self._bot,
                TelegramEnrollment.owner == session.owner,
                TelegramEnrollment.sender_id == sender,
            ).delete(synchronize_session=False)
            return True
