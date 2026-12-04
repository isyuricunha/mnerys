"""Durable getUpdates cursor, advanced only for a handled verified prefix."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.exc import IntegrityError

from core.database import TelegramPollCursor
from src.telegram_ingress import TELEGRAM_MAX_ID, TelegramPolledUpdate, require_telegram_polled_update


# Telegram can pick a new random update ID after about a week without
# updates. Old Telegram updates expire within 24h, so stop sending the
# old offset slightly before the provider's reset window.
_RESET_AFTER = 6 * 86400


class TelegramPollCursorConflict(RuntimeError):
    """Another poller advanced this bot; don't acknowledge a stale batch."""


@dataclass(frozen=True)
class TelegramPollPosition:
    bot_id: int
    previous_id: int | None
    advanced_at: int | None

    def offset(self, now: int) -> int | None:
        if self.previous_id is None or self.advanced_at is None or now - self.advanced_at >= _RESET_AFTER:
            return None
        return self.previous_id + 1


class SqlTelegramPollCursor:
    def __init__(self, sessions: Callable[..., Any], bot_id: int):
        if type(bot_id) is not int or not 1 <= bot_id <= TELEGRAM_MAX_ID:
            raise ValueError("A verified Telegram bot ID is required")
        self._sessions, self.bot_id = sessions, bot_id

    def read(self) -> TelegramPollPosition:
        with self._sessions() as db:
            row = db.get(TelegramPollCursor, self.bot_id)
            return TelegramPollPosition(
                self.bot_id, row.last_update_id if row else None, row.advanced_at if row else None,
            )

    def advance(self, position: TelegramPollPosition, resolved: TelegramPolledUpdate, *, now: int) -> TelegramPollPosition:
        require_telegram_polled_update(resolved)
        if resolved.bot_id != self.bot_id or position.bot_id != self.bot_id:
            raise TelegramPollCursorConflict("Cursor does not belong to this Telegram update")
        offset = position.offset(now)
        if offset is not None and resolved.update_id < offset:
            raise TelegramPollCursorConflict("Telegram update is behind the current cursor")
        try:
            with self._sessions.begin() as db:
                if position.previous_id is None:
                    db.add(TelegramPollCursor(bot_id=self.bot_id, last_update_id=resolved.update_id, advanced_at=now))
                else:
                    changed = db.query(TelegramPollCursor).filter(
                        TelegramPollCursor.bot_id == self.bot_id,
                        TelegramPollCursor.last_update_id == position.previous_id,
                        TelegramPollCursor.advanced_at == position.advanced_at,
                    ).update({"last_update_id": resolved.update_id, "advanced_at": now}, synchronize_session=False)
                    if changed != 1:
                        raise TelegramPollCursorConflict("Telegram cursor changed concurrently")
        except IntegrityError:
            raise TelegramPollCursorConflict("Telegram cursor changed concurrently") from None
        return TelegramPollPosition(self.bot_id, resolved.update_id, now)
