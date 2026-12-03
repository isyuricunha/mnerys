"""One bounded Telegram long-poll cycle. Nothing runs without an owner-enabled caller."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import time
from typing import Any

from src.gateway_admission import AdmissionDenied
from src.gateway_text_launch import GatewaySessionBusy
from src.telegram_bot_api import TelegramBotApi, TelegramDeliveryError
from src.telegram_enrollment import SqlTelegramEnrollment, TelegramEnrollmentDenied
from src.telegram_gateway import start_linked_telegram_attachment, start_linked_telegram_text
from src.telegram_ingress import (
    TELEGRAM_ATTACHMENT_KINDS, TelegramInbound, TelegramIngressDenied, accept_polled_update, read_polled_pairing_claim,
)
from src.telegram_poll_cursor import SqlTelegramPollCursor


@dataclass(frozen=True)
class TelegramPollCycle:
    handled: int
    started_turns: int
    pairing_replies_unconfirmed: int
    paused: bool


async def run_telegram_poll_cycle(
    services: Any, *, api: TelegramBotApi, cursor: SqlTelegramPollCursor, enrollment: SqlTelegramEnrollment,
    load_session: Callable[[str], Any], clock: Callable[[], float] = time.time,
    on_approval_callback: Callable[[TelegramInbound], Awaitable[None]] | None = None,
) -> TelegramPollCycle:
    """Durably advance only the handled prefix; a busy session pauses it.

    The caller is responsible for verifying bot identity at startup and
    keeping one poller per bot. Bot API errors bubble up for sane backoff;
    this worker never removes another installation's webhook.
    """
    if cursor.bot_id != api.bot_id or enrollment.bot_id != api.bot_id:
        raise ValueError("Telegram poll services must match the same bot")
    if getattr(services, "gateway_turn_records", None) is None:
        raise ValueError("Telegram polling requires durable Gateway turn records")
    position = await asyncio.to_thread(cursor.read)
    batch = await asyncio.to_thread(api.get_updates, next_offset=position.offset(int(clock())))
    handled = launched = unconfirmed = 0
    for item in batch:
        try:
            claim = read_polled_pairing_claim(item)
            if claim is not None:
                pending = await asyncio.to_thread(enrollment.claim, claim)
                try:
                    await asyncio.to_thread(
                        api.send_text, claim.sender_id, "Mnerys verification code: " + pending.verification_code,
                    )
                except TelegramDeliveryError:
                    # The one-use code was exchanged already. A lost reply
                    # must not resend it; the owner can start a new pairing.
                    unconfirmed += 1
            else:
                update = await asyncio.to_thread(accept_polled_update, item, bindings=enrollment)
                if update is not None and update.kind == "text":
                    started = start_linked_telegram_text(
                        services, update, bot_id=api.bot_id, bindings=enrollment,
                        load_session=load_session, now=int(clock()),
                    )
                    launched += 0 if started.get("replayed") else 1
                elif update is not None and update.kind in TELEGRAM_ATTACHMENT_KINDS:
                    started = await start_linked_telegram_attachment(
                        services, update, api=api, bindings=enrollment, load_session=load_session, clock=clock,
                    )
                    launched += 0 if started.get("replayed") else 1
                elif update is not None and update.kind == "callback" and on_approval_callback is not None:
                    await on_approval_callback(update)
                # Unsupported update shapes or disabled callbacks grant nothing.
        except GatewaySessionBusy:
            return TelegramPollCycle(handled, launched, unconfirmed, paused=True)
        except AdmissionDenied as exc:
            if exc.status_code >= 500:
                return TelegramPollCycle(handled, launched, unconfirmed, paused=True)
            # Closed routes/session lifetimes and invalid linked messages
            # are definitive denials. Do not leave the bot blocked behind one.
        except (TelegramEnrollmentDenied, TelegramIngressDenied):
            pass
        position = await asyncio.to_thread(cursor.advance, position, item, now=int(clock()))
        handled += 1
    return TelegramPollCycle(handled, launched, unconfirmed, paused=False)
