"""Admit a verified Telegram text update into the same Gateway as Web/CLI.

No outbound transport, webhook registration, or callback execution is
enabled here. The Telegram link grants only delegated text admission.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any
import uuid

from src.gateway_admission import AdmissionDenied, GatewayAdmission, Principal, SessionOwnership
from src.gateway_text_launch import start_admitted_text_turn
from src.telegram_ingress import TelegramBindingLookup, TelegramInbound, require_telegram_inbound


# The Bot API does not retain unacknowledged updates for over 24 hours.
# A small clock tolerance allows parsing a just-issued message.
_MAX_AGE = 24 * 60 * 60
_CLOCK_SKEW = 30


def current_private_text_binding(update: TelegramInbound, *, bot_id: int, bindings: TelegramBindingLookup, now: int):
    """Recheck an exact authenticated link before starting or delivering work."""
    require_telegram_inbound(update)
    if update.bot_id != bot_id or update.kind != "text":
        raise AdmissionDenied(403, "Telegram update is not eligible for text delivery")
    if not now - _MAX_AGE <= update.message_date <= now + _CLOCK_SKEW:
        raise AdmissionDenied(403, "Telegram update is outside the delivery window")
    if update.chat_id != update.sender_id or update.thread_id is not None:
        raise AdmissionDenied(403, "Only verified private Telegram links can start text turns")
    current = bindings.get((update.sender_id, update.chat_id, update.thread_id))
    if (
        current is None or current != update.binding or not current.incarnation_id
        or not current.link_id or type(current.linked_at) is not int or update.message_date <= current.linked_at
    ):
        raise AdmissionDenied(403, "Telegram update does not match a current private link")
    return current


def telegram_turn_key(update: TelegramInbound) -> tuple[str, str]:
    delivery_id = f"telegram-{update.bot_id}-{update.update_id}"
    # Keep the durable identity stable across relinks while refusing to read
    # the prior generation of a link, even if the host clock moves backwards.
    return (
        f"{delivery_id}-{update.binding.link_id}",
        uuid.uuid5(uuid.NAMESPACE_URL, "mnerys:telegram:" + delivery_id).hex,
    )


def start_linked_telegram_text(
    services: Any, update: TelegramInbound, *, bot_id: int, bindings: TelegramBindingLookup,
    load_session: Callable[[str], Any], now: int,
) -> dict:
    current = current_private_text_binding(update, bot_id=bot_id, bindings=bindings, now=now)
    try:
        session = load_session(current.session_id)
    except KeyError:
        session = None
    if (
        session is None or getattr(session, "id", None) != current.session_id
        or getattr(session, "owner", None) != current.owner_id
        or getattr(session, "incarnation_id", None) != current.incarnation_id
    ):
        raise AdmissionDenied(403, "Telegram linked session is no longer available")
    admission = GatewayAdmission().admit(
        Principal(current.owner_id, "telegram", frozenset({"chat"})),
        current.session_id, lambda _: SessionOwnership(owner_id=session.owner),
    )
    # Stable across retries and owner changes so an already handled update
    # can't run as a new owner's prompt. A foreign duplicate reveals nothing.
    key, turn_id = telegram_turn_key(update)
    return start_admitted_text_turn(
        services, admission, session, update.content, mode="chat",
        idempotency_key=key, replay_turn_id=turn_id,
    )
