"""Bounded status of one Telegram-origin turn, without transcript access."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from core.database import GatewayTurn, Session, TelegramReplyTarget, TelegramSessionLink
from src.gateway_admission import AdmissionDenied
from src.telegram_bot_api import TelegramBotApi, TelegramDeliveryError, TelegramRateLimited
from src.telegram_enrollment import SqlTelegramEnrollment
from src.telegram_gateway import (
    is_current_telegram_owner, require_current_private_binding, require_telegram_delivery_window,
    telegram_durable_turn_key,
)
from src.telegram_ingress import TelegramInbound, require_telegram_inbound


_MESSAGES = {
    "running": "The turn for that message is running.",
    "completed": "The turn for that message completed. This does not confirm Telegram delivery.",
    "failed": "The turn for that message failed.",
    "cancelled": "The turn for that message was cancelled.",
    "interrupted": "The turn for that message was interrupted.",
}
_COMPLETED_DELIVERY_MESSAGES = {
    "sent": "The turn for that message completed. Telegram acknowledged the reply.",
    "rejected": (
        "The turn for that message completed, but Mnerys could not send the full reply to Telegram. "
        "Read the saved answer in Mnerys."
    ),
    "unknown": (
        "The turn for that message completed, but delivery of the full reply could not be confirmed. "
        "Check the conversation in Mnerys."
    ),
}
_UNAVAILABLE = "No saved turn status is available for that message. Check the conversation in Mnerys."
_READ_FAILED = (
    "Mnerys could not read the saved turn status right now. "
    "Try /turnstatus again in reply to your original message."
)


class SqlTelegramTurnStatus:
    def __init__(self, sessions: Callable):
        self._sessions = sessions

    def read(self, update: TelegramInbound) -> tuple[str, str] | None:
        require_telegram_inbound(update)
        if (update.kind != "turn_status" or update.reply_message is None
                or update.sender_id != update.chat_id or update.thread_id is not None):
            return None
        binding = update.binding
        message_id, message_date = update.reply_message
        with self._sessions() as db:
            rows = db.query(
                GatewayTurn.status, TelegramReplyTarget.delivery_status, GatewayTurn.id,
                GatewayTurn.idempotency_key, TelegramReplyTarget.update_id,
            ).select_from(TelegramReplyTarget).join(
                GatewayTurn, GatewayTurn.id == TelegramReplyTarget.turn_id,
            ).join(
                TelegramSessionLink,
                (TelegramSessionLink.link_id == TelegramReplyTarget.link_id)
                & (TelegramSessionLink.bot_id == TelegramReplyTarget.bot_id)
                & (TelegramSessionLink.chat_id == TelegramReplyTarget.chat_id),
            ).join(Session, Session.id == TelegramSessionLink.session_id).filter(
                TelegramReplyTarget.bot_id == update.bot_id,
                TelegramReplyTarget.chat_id == update.chat_id,
                TelegramReplyTarget.link_id == binding.link_id,
                TelegramReplyTarget.inbound_message_id == message_id,
                TelegramReplyTarget.message_date == message_date,
                TelegramSessionLink.sender_id == update.sender_id,
                TelegramSessionLink.thread_key == 0,
                TelegramSessionLink.linked_at == binding.linked_at,
                TelegramSessionLink.linked_at < message_date,
                TelegramSessionLink.owner == binding.owner_id,
                TelegramSessionLink.incarnation_id == binding.incarnation_id,
                Session.id == binding.session_id,
                Session.owner == binding.owner_id,
                Session.incarnation_id == binding.incarnation_id,
                Session.archived.is_not(True),
                GatewayTurn.owner == binding.owner_id,
                GatewayTurn.session_id == binding.session_id,
                GatewayTurn.incarnation_id == binding.incarnation_id,
            ).limit(2).all()
        if len(rows) != 1:
            return None
        status, delivery_status, turn_id, idempotency_key, update_id = rows[0]
        expected_key, expected_turn = telegram_durable_turn_key(update.bot_id, update_id, binding.link_id)
        return (status, delivery_status) if (idempotency_key, turn_id) == (expected_key, expected_turn) else None


def reply_to_turn_status(
    services: Any, update: TelegramInbound, *, api: TelegramBotApi, enrollment: SqlTelegramEnrollment,
    statuses: SqlTelegramTurnStatus, now: int,
) -> None:
    require_telegram_inbound(update)
    if (update.kind != "turn_status" or update.bot_id != api.bot_id or update.bot_id != enrollment.bot_id
            or update.reply_message is None or update.sender_id != update.chat_id or update.thread_id is not None):
        return
    _, original_date = update.reply_message
    key = (update.sender_id, update.chat_id, None)
    try:
        require_telegram_delivery_window(update.message_date, now)
        require_telegram_delivery_window(original_date, now)
        current = require_current_private_binding(
            enrollment.get(key), message_date=original_date, link_id=update.binding.link_id,
        )
    except AdmissionDenied:
        return
    if current != update.binding or not is_current_telegram_owner(services, current.owner_id):
        return
    try:
        saved = statuses.read(update)
    except SQLAlchemyError:
        # The command has been consumed; distinguish a read error without replaying it
        # or disclosing the database details.
        message = _READ_FAILED
    else:
        message = _UNAVAILABLE
        if saved is not None:
            status, delivery_status = saved
            message = _MESSAGES.get(status, _UNAVAILABLE)
            if status == "completed":
                message = _COMPLETED_DELIVERY_MESSAGES.get(delivery_status, message)
    # Do not notify a route revoked or archived while the lookup was in flight.
    if enrollment.get(key) != current or not is_current_telegram_owner(services, current.owner_id):
        return
    try:
        api.send_text(update.chat_id, message)
    except TelegramRateLimited:
        raise  # The caller has already advanced the cursor; respect backoff.
    except TelegramDeliveryError:
        pass  # Optional passive receipt: never resend on ambiguous acknowledgement.
