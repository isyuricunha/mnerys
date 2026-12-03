"""Deliver final Gateway text to the verified Telegram route once per part.

No runtime worker, webhook or bot registration is started by this module.
An ambiguous send remains unknown; Bot API sendMessage has no idempotency key.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy.exc import IntegrityError

from core.database import TelegramReplyDelivery
from src.gateway_admission import AdmissionDenied
from src.gateway_turn_records import SqlTurnRecords
from src.telegram_bot_api import TelegramBotApi, TelegramDeliveryRejected, TelegramDeliveryUnknown
from src.telegram_gateway import current_private_text_binding, telegram_turn_key
from src.telegram_ingress import TelegramBindingLookup, TelegramInbound


@dataclass(frozen=True)
class TelegramReplyResult:
    status: str
    confirmed_parts: int = 0


class SqlTelegramReplyDelivery:
    def __init__(self, sessions: Callable):
        self._sessions = sessions

    def _read_status(self, key: tuple[int, str, int], link_id: str, chat_id: int) -> str | None:
        with self._sessions() as db:
            row = db.get(TelegramReplyDelivery, key)
            if row is None:
                return None
            if row.link_id != link_id or row.chat_id != chat_id:
                raise AdmissionDenied(409, "This reply belongs to a different Telegram link")
            return row.status

    def reserve(self, key: tuple[int, str, int], link_id: str, chat_id: int) -> str | None:
        existing = self._read_status(key, link_id, chat_id)
        if existing is not None:
            return existing
        try:
            with self._sessions.begin() as db:
                db.add(TelegramReplyDelivery(
                    bot_id=key[0], turn_id=key[1], part=key[2], link_id=link_id,
                    chat_id=chat_id, status="sending",
                ))
        except IntegrityError:
            existing = self._read_status(key, link_id, chat_id)
            if existing is None:
                raise
            return existing
        return None  # This caller owns the one permitted send attempt.

    def settle(self, key: tuple[int, str, int], status: str, sent_message_id: int | None = None) -> None:
        if status not in {"sent", "unknown", "rejected"} or (sent_message_id is None) != (status != "sent"):
            raise ValueError("Invalid Telegram delivery outcome")
        with self._sessions.begin() as db:
            changed = db.query(TelegramReplyDelivery).filter(
                TelegramReplyDelivery.bot_id == key[0], TelegramReplyDelivery.turn_id == key[1],
                TelegramReplyDelivery.part == key[2], TelegramReplyDelivery.status == "sending",
            ).update({"status": status, "sent_message_id": sent_message_id}, synchronize_session=False)
            if changed != 1:
                raise RuntimeError("Telegram delivery receipt could not be settled")


def _telegram_parts(text: str):
    # Use conservative UTF-16 counts, and never split a Unicode character.
    start = units = 0
    for pos, char in enumerate(text):
        width = 2 if ord(char) > 0xFFFF else 1
        if units + width > 4096:
            part = text[start:pos]
            if part.strip():
                yield part
            start, units = pos, 0
        units += width
    if text[start:].strip():
        yield text[start:]


def deliver_completed_telegram_reply(
    update: TelegramInbound, *, api: TelegramBotApi, bindings: TelegramBindingLookup,
    records: SqlTurnRecords, receipts: SqlTelegramReplyDelivery, now: int,
) -> TelegramReplyResult:
    """Return observable status; never infer delivery from an attempted send."""
    current = current_private_text_binding(update, bot_id=api.bot_id, bindings=bindings, now=now)
    key, turn_id = telegram_turn_key(update)
    turn = records.read_turn(turn_id=turn_id, owner=current.owner_id)
    if turn is None:
        return TelegramReplyResult("pending")
    if (
        turn["idempotency_key"] != key or turn["session_id"] != current.session_id
        or turn["incarnation_id"] != current.incarnation_id
    ):
        raise AdmissionDenied(409, "This reply does not belong to the current Telegram session")
    if turn["status"] == "running":
        return TelegramReplyResult("pending")
    if turn["status"] != "completed":
        return TelegramReplyResult("not_deliverable")
    text = records.read_completed_text(turn_id=turn_id, owner=current.owner_id)
    if not text:
        return TelegramReplyResult("not_deliverable")
    # Sanitize invalid Unicode only, not message semantics/format. Plain text
    # goes through the official API without Markdown interpretation.
    text = text.encode("utf-8", errors="replace").decode("utf-8")
    confirmed = 0
    for part_number, part in enumerate(_telegram_parts(text)):
        current_private_text_binding(update, bot_id=api.bot_id, bindings=bindings, now=now)
        receipt_key = (api.bot_id, turn_id, part_number)
        previous = receipts.reserve(receipt_key, current.link_id, update.chat_id)
        if previous == "sent":
            confirmed += 1
            continue
        if previous is not None:
            # A crash can leave the reservation in sending. No blind resend.
            return TelegramReplyResult("unknown" if previous == "sending" else previous, confirmed)
        try:
            current_private_text_binding(update, bot_id=api.bot_id, bindings=bindings, now=now)
        except AdmissionDenied:
            receipts.settle(receipt_key, "rejected")
            raise
        try:
            remote = api.send_text(update.chat_id, part, thread_id=update.thread_id)
        except TelegramDeliveryUnknown:
            receipts.settle(receipt_key, "unknown")
            return TelegramReplyResult("unknown", confirmed)
        except TelegramDeliveryRejected:
            receipts.settle(receipt_key, "rejected")
            return TelegramReplyResult("rejected", confirmed)
        receipts.settle(receipt_key, "sent", remote.message_id)
        confirmed += 1
    return TelegramReplyResult("sent", confirmed)
