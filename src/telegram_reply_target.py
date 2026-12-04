"""Small durable projection of a verified Telegram route for final delivery."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import time

from sqlalchemy import and_, or_

from core.database import GatewayTurn, TelegramReplyDelivery, TelegramReplyTarget
from src.telegram_ingress import TELEGRAM_CHAT_KINDS, TelegramInbound, require_telegram_inbound


@dataclass(frozen=True)
class SavedTelegramTarget:
    turn_id: str
    bot_id: int
    update_id: int
    chat_id: int
    message_date: int
    link_id: str


def project_telegram_reply_target(update: TelegramInbound, turn_id: str):
    """Return a DB-only projection for a verified private Telegram turn."""
    require_telegram_inbound(update)
    if (
        update.kind not in TELEGRAM_CHAT_KINDS or update.sender_id != update.chat_id
        or update.thread_id is not None or not update.binding.link_id
    ):
        raise ValueError("A verified private Telegram chat route is required")

    def project(db):
        db.add(TelegramReplyTarget(
            turn_id=turn_id, bot_id=update.bot_id, update_id=update.update_id,
            chat_id=update.chat_id, message_date=update.message_date, link_id=update.binding.link_id,
            inbound_message_id=update.message_id,
        ))

    return project


TELEGRAM_REPLY_IN_FLIGHT_SECONDS = 60


_FINISHED = {"sent", "not_deliverable", "unknown", "rejected"}


class SqlTelegramReplyTargets:
    def __init__(self, sessions: Callable):
        self._sessions = sessions

    def get(self, turn_id: str) -> SavedTelegramTarget | None:
        with self._sessions() as db:
            row = db.get(TelegramReplyTarget, turn_id)
            if row is None:
                return None
            return SavedTelegramTarget(
                row.turn_id, row.bot_id, row.update_id, row.chat_id, row.message_date, row.link_id,
            )


    def ready_turn_ids(self, *, bot_id: int, limit: int = 8, now: int | None = None) -> list[str]:
        """Select final targets outside provider backoff and the send reservation window."""
        return self._turn_ids(
            bot_id, ("completed", "failed", "cancelled", "interrupted"), limit,
            now=int(time.time()) if now is None else now,
        )

    def running_turn_ids(self, *, bot_id: int, limit: int = 8) -> list[str]:
        return self._turn_ids(bot_id, ("running",), limit)

    def _turn_ids(self, bot_id: int, states: tuple[str, ...], limit: int, *, now: int | None = None) -> list[str]:
        if type(limit) is not int or not 1 <= limit <= 32:
            raise ValueError("Invalid Telegram reply batch size")
        with self._sessions() as db:
            rows = db.query(TelegramReplyTarget.turn_id).join(
                GatewayTurn, GatewayTurn.id == TelegramReplyTarget.turn_id,
            ).filter(
                TelegramReplyTarget.bot_id == bot_id,
                TelegramReplyTarget.delivery_status == "pending",
                GatewayTurn.status.in_(states),
            )
            if now is not None:
                # Waiting receipts must not occupy slots in the bounded
                # batch. Expired reservations stay eligible for settlement
                # as unknown, never as a second send attempt.
                waiting = db.query(TelegramReplyDelivery.part).filter(
                    TelegramReplyDelivery.bot_id == TelegramReplyTarget.bot_id,
                    TelegramReplyDelivery.turn_id == TelegramReplyTarget.turn_id,
                    or_(
                        and_(TelegramReplyDelivery.status == "rate_limited", TelegramReplyDelivery.retry_at > now),
                        and_(
                            TelegramReplyDelivery.status == "sending",
                            TelegramReplyDelivery.reserved_at > now - TELEGRAM_REPLY_IN_FLIGHT_SECONDS,
                        ),
                    ),
                ).exists()
                rows = rows.filter(~waiting)
            return [row.turn_id for row in rows.order_by(
                TelegramReplyTarget.message_date, TelegramReplyTarget.turn_id,
            ).limit(limit)]

    def finish(self, *, bot_id: int, turn_id: str, status: str) -> bool:
        if status not in _FINISHED:
            raise ValueError("Invalid Telegram reply outcome")
        with self._sessions.begin() as db:
            return db.query(TelegramReplyTarget).filter(
                TelegramReplyTarget.bot_id == bot_id, TelegramReplyTarget.turn_id == turn_id,
                TelegramReplyTarget.delivery_status == "pending",
            ).update({"delivery_status": status}, synchronize_session=False) == 1
