"""Small durable projection of a verified Telegram route for final delivery."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from core.database import TelegramReplyTarget
from src.telegram_ingress import TelegramInbound, require_telegram_inbound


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
    if update.kind != "text" or update.sender_id != update.chat_id or update.thread_id is not None or not update.binding.link_id:
        raise ValueError("A verified private Telegram text route is required")

    def project(db):
        db.add(TelegramReplyTarget(
            turn_id=turn_id, bot_id=update.bot_id, update_id=update.update_id,
            chat_id=update.chat_id, message_date=update.message_date, link_id=update.binding.link_id,
        ))

    return project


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
