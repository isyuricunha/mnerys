"""Deliver final Gateway text to the verified Telegram route once per part.

No runtime worker, webhook or bot registration is started by this module.
An ambiguous send remains unknown; Bot API sendMessage has no idempotency key.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from math import ceil
from time import monotonic

from sqlalchemy.exc import IntegrityError

from core.database import TelegramReplyDelivery
from src.gateway_admission import AdmissionDenied
from src.gateway_turn_records import SqlTurnRecords
from src.telegram_bot_api import TelegramBotApi, TelegramDeliveryRejected, TelegramDeliveryUnknown, TelegramRateLimited
from src.telegram_gateway import current_private_delivery_route, require_telegram_delivery_window, telegram_durable_turn_key
from src.telegram_ingress import TelegramBindingLookup
from src.telegram_reply_target import TELEGRAM_REPLY_IN_FLIGHT_SECONDS, SqlTelegramReplyTargets


@dataclass(frozen=True)
class TelegramReplyResult:
    status: str
    confirmed_parts: int = 0


class SqlTelegramReplyDelivery:
    def __init__(self, sessions: Callable):
        self._sessions = sessions

    def _read_status(self, key: tuple[int, str, int], link_id: str, chat_id: int, now: int) -> str | None:
        with self._sessions() as db:
            row = db.get(TelegramReplyDelivery, key)
            if row is None:
                return None
            if row.link_id != link_id or row.chat_id != chat_id:
                raise AdmissionDenied(409, "This reply belongs to a different Telegram link")
            if row.status == "sending":
                # A restarted worker preserves uncertainty. An attempt old
                # enough to have lost its process is never sent again.
                return "unknown" if now - row.reserved_at >= TELEGRAM_REPLY_IN_FLIGHT_SECONDS else "in_flight"
            if row.status == "rate_limited":
                return "retry_due" if row.retry_at is not None and row.retry_at <= now else "rate_limited"
            return row.status

    def reserve(self, key: tuple[int, str, int], link_id: str, chat_id: int, *, now: int) -> str | None:
        existing = self._read_status(key, link_id, chat_id, now)
        if existing == "retry_due":
            with self._sessions.begin() as db:
                changed = db.query(TelegramReplyDelivery).filter(
                    TelegramReplyDelivery.bot_id == key[0], TelegramReplyDelivery.turn_id == key[1],
                    TelegramReplyDelivery.part == key[2], TelegramReplyDelivery.link_id == link_id,
                    TelegramReplyDelivery.chat_id == chat_id, TelegramReplyDelivery.status == "rate_limited",
                    TelegramReplyDelivery.retry_at <= now,
                ).update({"status": "sending", "reserved_at": now, "retry_at": None}, synchronize_session=False)
            return None if changed == 1 else "in_flight"
        if existing is not None:
            return existing
        try:
            with self._sessions.begin() as db:
                db.add(TelegramReplyDelivery(
                    bot_id=key[0], turn_id=key[1], part=key[2], link_id=link_id,
                    chat_id=chat_id, status="sending", reserved_at=now,
                ))
        except IntegrityError:
            existing = self._read_status(key, link_id, chat_id, now)
            if existing is None:
                raise
            return "rate_limited" if existing == "retry_due" else existing
        return None  # This caller owns the one permitted send attempt.

    def settle(
        self, key: tuple[int, str, int], status: str, sent_message_id: int | None = None, *, retry_at: int | None = None,
    ) -> None:
        if (
            status not in {"sent", "unknown", "rejected", "rate_limited"}
            or (sent_message_id is None) != (status != "sent")
            or (retry_at is None) != (status != "rate_limited")
        ):
            raise ValueError("Invalid Telegram delivery outcome")
        with self._sessions.begin() as db:
            changed = db.query(TelegramReplyDelivery).filter(
                TelegramReplyDelivery.bot_id == key[0], TelegramReplyDelivery.turn_id == key[1],
                TelegramReplyDelivery.part == key[2], TelegramReplyDelivery.status == "sending",
            ).update({
                "status": status, "sent_message_id": sent_message_id, "retry_at": retry_at,
            }, synchronize_session=False)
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
    turn_id: str, *, api: TelegramBotApi, bindings: TelegramBindingLookup,
    targets: SqlTelegramReplyTargets, records: SqlTurnRecords, receipts: SqlTelegramReplyDelivery, now: int,
    clock: Callable[[], float] | None = None,
) -> TelegramReplyResult:
    """Resume a server-projected delivery without retaining the original input."""
    delivery_started = monotonic()
    target = targets.get(turn_id)
    if target is None or target.bot_id != api.bot_id:
        return TelegramReplyResult("not_deliverable")
    key, expected_id = telegram_durable_turn_key(target.bot_id, target.update_id, target.link_id)
    if turn_id != expected_id:
        raise AdmissionDenied(409, "Invalid Telegram turn delivery target")

    def current_time() -> int:
        return max(now, int(clock())) if clock is not None else now + int(monotonic() - delivery_started)

    def check_route():
        return current_private_delivery_route(
            chat_id=target.chat_id, message_date=target.message_date, link_id=target.link_id,
            bindings=bindings, now=current_time(),
        )

    current = check_route()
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
        check_route()
        receipt_key = (api.bot_id, turn_id, part_number)
        # A prior send or a database operation can consume the remaining
        # delivery window. Recheck again after acquiring the reservation.
        previous = receipts.reserve(receipt_key, current.link_id, target.chat_id, now=current_time())
        if previous == "sent":
            confirmed += 1
            continue
        if previous is not None:
            return TelegramReplyResult(previous, confirmed)
        try:
            check_route()
            # The route lookup can block on storage; use the clock again
            # immediately before handing a new message to the transport.
            require_telegram_delivery_window(target.message_date, current_time())
        except AdmissionDenied:
            receipts.settle(receipt_key, "rejected")
            raise
        try:
            remote = api.send_text(target.chat_id, part)
        except TelegramRateLimited as exc:
            # A native 429 explicitly rejected that attempt. Count the
            # provider's delay from the response, not the request start.
            rejected_at = int(clock()) if clock is not None else now + ceil(monotonic() - delivery_started)
            retry_at = max(now, rejected_at) + exc.retry_after
            receipts.settle(receipt_key, "rate_limited", retry_at=retry_at)
            return TelegramReplyResult("rate_limited", confirmed)
        except TelegramDeliveryUnknown:
            receipts.settle(receipt_key, "unknown")
            return TelegramReplyResult("unknown", confirmed)
        except TelegramDeliveryRejected:
            receipts.settle(receipt_key, "rejected")
            return TelegramReplyResult("rejected", confirmed)
        receipts.settle(receipt_key, "sent", remote.message_id)
        confirmed += 1
    return TelegramReplyResult("sent", confirmed)
