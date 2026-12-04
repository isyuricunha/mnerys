"""Admit a verified Telegram text update into the same Gateway as Web/CLI.

No outbound transport, webhook registration, or callback execution is
enabled here. The private link admits only delegated read-only chat and supported attachments.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from typing import Any
import uuid

from src.gateway_admission import AdmissionDenied, GatewayAdmission, Principal, SessionOwnership
from src.gateway_text_launch import (
    read_exact_transport_replay, require_idle_transport_session, start_admitted_text_turn,
)
from src.telegram_bot_api import (
    TelegramBotApi, TelegramDeliveryRejected, TelegramDeliveryUnknown, TelegramDocumentRejected, TelegramRateLimited,
)
from src.telegram_ingress import (
    TELEGRAM_ATTACHMENT_KINDS, TELEGRAM_CHAT_KINDS, TelegramBinding, TelegramBindingLookup,
    TelegramImageDocument, TelegramInbound, TelegramPhoto, require_telegram_inbound,
)
from src.telegram_reply_target import project_telegram_reply_target


# The Bot API does not retain unacknowledged updates for over 24 hours.
# A small clock tolerance allows parsing a just-issued message.
_MAX_AGE = 24 * 60 * 60
_CLOCK_SKEW = 30


class TelegramChatPolicyDenied(AdmissionDenied):
    """The shared owner model policy or message allowance refused a new turn."""


class TelegramImageRouteUnavailable(AdmissionDenied):
    """The linked route is not confirmed for images before any download."""

    def __init__(self) -> None:
        super().__init__(422, "The linked route does not support this image request")


def require_telegram_delivery_window(message_date: int, now: int) -> None:
    if not now - _MAX_AGE <= message_date <= now + _CLOCK_SKEW:
        raise AdmissionDenied(403, "Telegram update is outside the delivery window")


def require_current_private_binding(
    current: TelegramBinding | None, *, message_date: int, link_id: str,
) -> TelegramBinding:
    """Require the exact route generation and a message after its confirmation."""
    if (
        current is None or not current.incarnation_id or not current.link_id or current.link_id != link_id
        or type(current.linked_at) is not int or message_date <= current.linked_at
    ):
        raise AdmissionDenied(403, "Telegram update does not match a current private link")
    return current


def current_private_delivery_route(
    *, chat_id: int, message_date: int, link_id: str, bindings: TelegramBindingLookup, now: int,
) -> TelegramBinding:
    """Recheck an exact active private route before starting or delivering work."""
    require_telegram_delivery_window(message_date, now)
    return require_current_private_binding(
        bindings.get((chat_id, chat_id, None)), message_date=message_date, link_id=link_id,
    )


def current_private_input_binding(
    update: TelegramInbound, *, bot_id: int, bindings: TelegramBindingLookup, now: int,
) -> TelegramBinding:
    require_telegram_inbound(update)
    if update.bot_id != bot_id or update.kind not in TELEGRAM_CHAT_KINDS:
        raise AdmissionDenied(403, "Telegram update is not eligible for text delivery")
    if update.chat_id != update.sender_id or update.thread_id is not None:
        raise AdmissionDenied(403, "Only verified private Telegram links can start text turns")
    current = current_private_delivery_route(
        chat_id=update.chat_id, message_date=update.message_date,
        link_id=update.binding.link_id, bindings=bindings, now=now,
    )
    if current != update.binding:
        raise AdmissionDenied(403, "Telegram update does not match a current private link")
    return current


def telegram_durable_turn_key(bot_id: int, update_id: int, link_id: str) -> tuple[str, str]:
    delivery_id = f"telegram-{bot_id}-{update_id}"
    # Keep the durable identity stable across relinks while refusing to read
    # the prior generation of a link, even if the host clock moves backwards.
    return (
        f"{delivery_id}-{link_id}",
        uuid.uuid5(uuid.NAMESPACE_URL, "mnerys:telegram:" + delivery_id).hex,
    )


def telegram_turn_key(update: TelegramInbound) -> tuple[str, str]:
    return telegram_durable_turn_key(update.bot_id, update.update_id, update.binding.link_id)


def is_current_telegram_owner(services: Any, owner: str) -> bool:
    users = getattr(getattr(services, "auth_manager", None), "users", None)
    return isinstance(users, Mapping) and owner in users


def require_telegram_chat_limits(services: Any, owner: str, session: Any) -> dict:
    from fastapi import HTTPException
    from routes.chat_helpers import enforce_owner_chat_limits

    if not is_current_telegram_owner(services, owner):
        raise AdmissionDenied(403, "The linked Mnerys account is no longer active")
    try:
        return enforce_owner_chat_limits(services.auth_manager, owner, session)
    except HTTPException as exc:
        denial = TelegramChatPolicyDenied if exc.status_code in (403, 429) else AdmissionDenied
        raise denial(exc.status_code, "The linked account cannot use this model or has reached its limit") from None


def _prepare_linked_turn(
    services: Any, update: TelegramInbound, *, bot_id: int, bindings: TelegramBindingLookup,
    load_session: Callable[[str], Any], now: int,
):
    current = current_private_input_binding(update, bot_id=bot_id, bindings=bindings, now=now)
    try:
        session = load_session(current.session_id)
    except KeyError:
        session = None
    if (
        session is None or getattr(session, "id", None) != current.session_id
        or getattr(session, "owner", None) != current.owner_id
        or getattr(session, "incarnation_id", None) != current.incarnation_id
        or getattr(session, "archived", False) is True
    ):
        raise AdmissionDenied(403, "Telegram linked session is no longer available")
    require_telegram_chat_limits(services, current.owner_id, session)
    admission = GatewayAdmission().admit(
        Principal(current.owner_id, "telegram", frozenset({"chat"})),
        current.session_id, lambda _: SessionOwnership(owner_id=session.owner),
    )
    return admission, session


def _start_prepared_linked_turn(services, update, admission, session, *, attachment_ids=(), image_attachment_id=None):
    # Stable across retries and owner changes so an already handled update
    # can't run as a new owner's prompt. A foreign duplicate reveals nothing.
    key, turn_id = telegram_turn_key(update)
    return start_admitted_text_turn(
        services, admission, session, update.content, mode="chat",
        idempotency_key=key, replay_turn_id=turn_id,
        project_new=project_telegram_reply_target(update, turn_id), attachment_ids=attachment_ids,
        **({"image_attachment_id": image_attachment_id} if image_attachment_id is not None else {}),
    )


def start_linked_telegram_text(
    services: Any, update: TelegramInbound, *, bot_id: int, bindings: TelegramBindingLookup,
    load_session: Callable[[str], Any], now: int,
) -> dict:
    require_telegram_inbound(update)
    if update.kind != "text":
        raise AdmissionDenied(403, "Telegram update is not eligible for text delivery")
    admission, session = _prepare_linked_turn(
        services, update, bot_id=bot_id, bindings=bindings, load_session=load_session, now=now,
    )
    return _start_prepared_linked_turn(services, update, admission, session)


def _store_owned_text_document(services, *, owner: str, bot_id: int, actor: int, suffix: str, payload: bytes) -> str:
    from src.gateway_owned_text_upload import store_owned_text_document

    try:
        return store_owned_text_document(
            services, owner=owner, origin=f"telegram:{bot_id}:{actor}",
            name="telegram-attachment" + suffix, payload=payload,
        )
    except AdmissionDenied as exc:
        if exc.status_code == 429:
            raise AdmissionDenied(503, "The owner upload service is temporarily rate-limited") from None
        raise


async def start_linked_telegram_attachment(
    services: Any, update: TelegramInbound, *, api: TelegramBotApi, bindings: TelegramBindingLookup,
    load_session: Callable[[str], Any], clock: Callable[[], float],
) -> dict:
    require_telegram_inbound(update)
    attachment = update.attachment
    if update.kind not in TELEGRAM_ATTACHMENT_KINDS or attachment is None:
        raise AdmissionDenied(403, "Only a verified Telegram attachment is accepted")
    admission, session = _prepare_linked_turn(
        services, update, bot_id=api.bot_id, bindings=bindings, load_session=load_session, now=int(clock()),
    )
    if getattr(services, "text_persistence", None) is None or getattr(services, "gateway_turn_records", None) is None:
        raise AdmissionDenied(503, "Telegram attachments require the persisted Gateway")
    key, turn_id = telegram_turn_key(update)
    previous = read_exact_transport_replay(
        services.gateway_turn_records, owner=admission.principal.owner_id, session_id=session.id,
        incarnation_id=session.incarnation_id, turn_id=turn_id, idempotency_key=key,
    )
    if previous is not None:
        return previous
    require_idle_transport_session(session.id)
    photo = isinstance(attachment, TelegramPhoto)
    image = photo or isinstance(attachment, TelegramImageDocument)
    target_route = None
    if image:
        from src.gateway_image_input import require_gateway_image_route

        try:
            target_route = require_gateway_image_route(admission, session)
        except AdmissionDenied as exc:
            if exc.status_code == 422:
                raise TelegramImageRouteUnavailable() from None
            raise
    try:
        fetch = api.fetch_photo if photo else api.fetch_image_document if image else api.fetch_text_document
        payload = await asyncio.to_thread(fetch, attachment)
    except TelegramRateLimited:
        raise
    except (TelegramDocumentRejected, TelegramDeliveryRejected):
        raise AdmissionDenied(422, "Telegram did not provide an eligible attachment") from None
    except TelegramDeliveryUnknown:
        raise AdmissionDenied(503, "Telegram attachment download is temporarily unavailable") from None
    current = current_private_input_binding(update, bot_id=api.bot_id, bindings=bindings, now=int(clock()))
    if image:
        from src.gateway_owned_image_upload import detect_imported_image_extension, store_owned_image

        admission, session = _prepare_linked_turn(
            services, update, bot_id=api.bot_id, bindings=bindings, load_session=load_session, now=int(clock()),
        )
        if require_gateway_image_route(admission, session) != target_route:
            raise AdmissionDenied(409, "The Telegram image route changed during download")
        extension = (
            detect_imported_image_extension(payload) if photo
            else "png" if attachment.suffix == ".png" else "jpg"
        )
        attachment_id = await asyncio.to_thread(
            store_owned_image, services, owner=current.owner_id,
            origin=f"telegram:{api.bot_id}:{update.sender_id}", extension=extension, payload=payload,
        )
    else:
        attachment_id = await asyncio.to_thread(
            _store_owned_text_document, services, owner=current.owner_id, bot_id=api.bot_id,
            actor=update.sender_id, suffix=attachment.suffix, payload=payload,
        )
    admission, session = _prepare_linked_turn(
        services, update, bot_id=api.bot_id, bindings=bindings, load_session=load_session, now=int(clock()),
    )
    if image:
        if require_gateway_image_route(admission, session) != target_route:
            raise AdmissionDenied(409, "The Telegram image route changed while preparing the upload")
        return _start_prepared_linked_turn(services, update, admission, session, image_attachment_id=attachment_id)
    return _start_prepared_linked_turn(services, update, admission, session, attachment_ids=(attachment_id,))
