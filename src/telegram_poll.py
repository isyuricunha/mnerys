"""One bounded Telegram long-poll cycle. Nothing runs without an owner-enabled caller."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import time
from typing import Any

from src.gateway_admission import AdmissionDenied
from src.gateway_text_launch import GatewaySessionBusy
from src.telegram_bot_api import TelegramBotApi, TelegramDeliveryError, TelegramRateLimited
from src.telegram_enrollment import SqlTelegramEnrollment, TelegramEnrollmentDenied
from src.telegram_gateway import (
    TelegramChatPolicyDenied, TelegramImageRouteUnavailable, current_private_delivery_route,
    is_current_telegram_owner, require_current_private_binding,
    require_telegram_delivery_window,
    start_linked_telegram_attachment,
    start_linked_telegram_text,
)
from src.telegram_ingress import (
    TELEGRAM_ATTACHMENT_KINDS, TelegramImageDocument, TelegramInbound, TelegramIngressDenied, TelegramPhoto,
    TelegramTextDocument,
    accept_polled_update, read_polled_pairing_claim, require_telegram_inbound,
)
from src.telegram_poll_cursor import SqlTelegramPollCursor
from src.telegram_turn_status import SqlTelegramTurnStatus, reply_to_turn_status


@dataclass(frozen=True)
class TelegramPollCycle:
    handled: int
    started_turns: int
    pairing_replies_unconfirmed: int
    paused: bool


def _reply_to_link_command(
    services: Any, update: TelegramInbound, *, api: TelegramBotApi, enrollment: SqlTelegramEnrollment, now: int,
) -> None:
    require_telegram_inbound(update)
    if (update.kind not in ("link_status", "link_help") or update.bot_id != api.bot_id
            or update.sender_id != update.chat_id or update.thread_id is not None):
        return
    try:
        require_telegram_delivery_window(update.message_date, now)
        status = enrollment.read_private_link_status((update.sender_id, update.chat_id, None))
        if status is None:
            return
        current, state = status
        require_current_private_binding(current, message_date=update.message_date, link_id=update.binding.link_id)
    except AdmissionDenied:
        return
    if current != update.binding or not is_current_telegram_owner(services, current.owner_id):
        return
    if state == "archived":
        message = "Telegram link paused: restore the conversation in Mnerys to continue."
    elif state == "active":
        message = (
            "Use /status to check this link. Reply to your original message with /turnstatus "
            "to check that turn and its reply delivery. To cancel a turn, use Mnerys outside Telegram."
            if update.kind == "link_help" else "This Telegram chat is linked to an active Mnerys conversation."
        )
    else:
        return
    try:
        api.send_text(update.chat_id, message)
    except TelegramRateLimited:
        # The cursor already covers this command; let the poller honor the cooldown.
        raise
    except TelegramDeliveryError:
        # This passive receipt is an at-most-once attempt; the owner can ask again.
        pass


def _reply_to_rejected_attachment(
    services: Any, update: TelegramInbound, *, api: TelegramBotApi, enrollment: SqlTelegramEnrollment, now: int,
    image_route_unavailable: bool = False,
) -> None:
    if image_route_unavailable:
        if update.kind not in TELEGRAM_ATTACHMENT_KINDS or not isinstance(
            update.attachment, (TelegramImageDocument, TelegramPhoto),
        ):
            return
        message = (
            "Mnerys did not start an image turn. In the linked Mnerys conversation, "
            "select a registered model with image input enabled, then send the image again."
        )
    elif update.kind == "unsupported_document":
        message = (
            "Mnerys could not use that document. Send a non-empty UTF-8 .txt or .md file up to 32 KiB, "
            "or a PNG or JPEG file up to 2 MiB and 2048 × 2048 pixels with a vision-enabled model."
        )
    elif update.kind == "document" and isinstance(update.attachment, TelegramTextDocument):
        message = "Mnerys could not use that document. Try sending a non-empty UTF-8 .txt or .md file up to 32 KiB."
    else:
        return
    _reply_to_current_private_input(services, update, api=api, enrollment=enrollment, now=now, message=message)


def _reply_to_current_private_input(
    services: Any, update: TelegramInbound, *, api: TelegramBotApi,
    enrollment: SqlTelegramEnrollment, now: int, message: str,
) -> None:
    require_telegram_inbound(update)
    if update.bot_id != api.bot_id or update.sender_id != update.chat_id or update.thread_id is not None:
        return
    try:
        current = current_private_delivery_route(
            chat_id=update.chat_id, message_date=update.message_date, link_id=update.binding.link_id,
            bindings=enrollment, now=now,
        )
    except AdmissionDenied:
        return
    if current != update.binding or not is_current_telegram_owner(services, current.owner_id):
        return
    try:
        api.send_text(update.chat_id, message)
    except TelegramRateLimited:
        raise  # The cursor already covers this resolved input.
    except TelegramDeliveryError:
        pass  # Optional guidance; never resend an uncertain acknowledgement.


async def run_telegram_poll_cycle(
    services: Any, *, api: TelegramBotApi, cursor: SqlTelegramPollCursor, enrollment: SqlTelegramEnrollment,
    load_session: Callable[[str], Any], clock: Callable[[], float] = time.time,
    on_approval_callback: Callable[[TelegramInbound], Awaitable[None]] | None = None,
    turn_statuses: SqlTelegramTurnStatus | None = None,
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
        update = None
        try:
            claim = read_polled_pairing_claim(item)
            if claim is not None:
                pending = await asyncio.to_thread(enrollment.claim, claim)
                try:
                    await asyncio.to_thread(
                        api.send_text, claim.sender_id, "Mnerys verification code: " + pending.verification_code,
                    )
                except TelegramRateLimited:
                    # The one-use claim is resolved. Preserve the rest of the
                    # batch for the next poll, but never resend this code.
                    await asyncio.to_thread(cursor.advance, position, item, now=int(clock()))
                    raise
                except TelegramDeliveryError:
                    # The one-use code was exchanged already. A lost reply
                    # must not resend it; the owner can start a new pairing.
                    unconfirmed += 1
            else:
                update = await asyncio.to_thread(
                    accept_polled_update, item, bindings=enrollment,
                    private_status_binding=enrollment.private_status_binding, notify_unsupported_document=True,
                )
                if update is not None and update.kind in ("link_status", "link_help"):
                    # Record the command before sending any optional reply. A crash or lost
                    # acknowledgement must not repeat a message after restart.
                    position = await asyncio.to_thread(cursor.advance, position, item, now=int(clock()))
                    handled += 1
                    await asyncio.to_thread(
                        _reply_to_link_command, services, update, api=api, enrollment=enrollment, now=int(clock()),
                    )
                    continue
                if update is not None and update.kind == "turn_status" and turn_statuses is not None:
                    position = await asyncio.to_thread(cursor.advance, position, item, now=int(clock()))
                    handled += 1
                    await asyncio.to_thread(
                        reply_to_turn_status, services, update, api=api, enrollment=enrollment,
                        statuses=turn_statuses, now=int(clock()),
                    )
                    continue
                if update is not None and update.kind == "unsupported_document":
                    position = await asyncio.to_thread(cursor.advance, position, item, now=int(clock()))
                    handled += 1
                    await asyncio.to_thread(
                        _reply_to_rejected_attachment, services, update, api=api, enrollment=enrollment, now=int(clock()),
                    )
                    continue
                if update is not None and update.kind == "text":
                    started = start_linked_telegram_text(
                        services, update, bot_id=api.bot_id, bindings=enrollment,
                        load_session=load_session, now=int(clock()),
                    )
                    launched += 0 if started.get("replayed") else 1
                elif update is not None and update.kind in TELEGRAM_ATTACHMENT_KINDS:
                    try:
                        started = await start_linked_telegram_attachment(
                            services, update, api=api, bindings=enrollment, load_session=load_session, clock=clock,
                        )
                    except AdmissionDenied as exc:
                        image_route_unavailable = isinstance(exc, TelegramImageRouteUnavailable)
                        if not image_route_unavailable and (
                            exc.status_code != 422 or not isinstance(update.attachment, TelegramTextDocument)
                        ):
                            raise
                        position = await asyncio.to_thread(cursor.advance, position, item, now=int(clock()))
                        handled += 1
                        await asyncio.to_thread(
                            _reply_to_rejected_attachment, services, update,
                            api=api, enrollment=enrollment, now=int(clock()),
                            image_route_unavailable=image_route_unavailable,
                        )
                        continue
                    launched += 0 if started.get("replayed") else 1
                elif update is not None and update.kind == "callback" and on_approval_callback is not None:
                    await on_approval_callback(update)
                # Unsupported update shapes or disabled callbacks grant nothing.
        except TelegramChatPolicyDenied as exc:
            position = await asyncio.to_thread(cursor.advance, position, item, now=int(clock()))
            handled += 1
            if update is not None and (update.kind == "text" or update.kind in TELEGRAM_ATTACHMENT_KINDS):
                message = (
                    "Mnerys did not start a turn. The linked account cannot use this model. "
                    "Choose an allowed model in Mnerys, then send a new message."
                    if exc.status_code == 403 else
                    "Mnerys did not start a turn. The linked account reached its message limit. "
                    "Try a new message after the allowance resets."
                )
                await asyncio.to_thread(
                    _reply_to_current_private_input, services, update,
                    api=api, enrollment=enrollment, now=int(clock()), message=message,
                )
            continue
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
