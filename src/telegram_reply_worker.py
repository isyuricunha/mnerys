"""One bounded pass over durable Telegram actions that are ready to deliver."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import time

from src.gateway_admission import AdmissionDenied
from src.gateway_turn_records import SqlTurnRecords
from src.telegram_bot_api import TelegramBotApi
from src.telegram_ingress import TelegramBindingLookup
from src.telegram_reply_delivery import SqlTelegramReplyDelivery, deliver_completed_telegram_reply
from src.telegram_reply_target import SqlTelegramReplyTargets


@dataclass(frozen=True)
class TelegramReplyBatch:
    completed: int
    confirmed: int


async def run_telegram_reply_batch(
    *, api: TelegramBotApi, bindings: TelegramBindingLookup, records: SqlTurnRecords,
    targets: SqlTelegramReplyTargets, receipts: SqlTelegramReplyDelivery,
    clock: Callable[[], float] = time.time,
) -> TelegramReplyBatch:
    """Read only this bot's work; no polling or external startup side effects."""
    pending = await asyncio.to_thread(targets.ready_turn_ids, bot_id=api.bot_id, now=int(clock()))
    completed = confirmed = 0
    for turn_id in pending:
        try:
            result = await asyncio.to_thread(
                deliver_completed_telegram_reply, turn_id, api=api, bindings=bindings,
                records=records, targets=targets, receipts=receipts, now=int(clock()), clock=clock,
            )
            status = result.status
        except AdmissionDenied:
            status = "not_deliverable"  # Revoked/replaced/expired, not a reason to try again.
        if status in {"pending", "in_flight", "rate_limited"}:
            continue
        settled = await asyncio.to_thread(targets.finish, bot_id=api.bot_id, turn_id=turn_id, status=status)
        if settled:
            completed += 1
            confirmed += int(status == "sent")
    return TelegramReplyBatch(completed, confirmed)
