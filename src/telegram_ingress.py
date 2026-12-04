"""Fail-closed Telegram webhook acceptance, before the shared Gateway.

This parser does not create sessions, issue Gateway credentials or grant tool
approvals. Its trusted bindings must come from owner-authorized enrollment.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from hmac import compare_digest
import json
import re
from typing import Literal, Protocol

from src.gateway_owned_image_upload import MAX_IMAGE_EDGE, MAX_IMPORTED_IMAGE_BYTES


_SECRET = re.compile(r"[A-Za-z0-9_-]{1,256}")
TELEGRAM_MAX_ID = (1 << 52) - 1
_MAX_TEXT = 4096
TELEGRAM_ATTACHMENT_KINDS = frozenset({"document", "photo"})
TELEGRAM_CHAT_KINDS = TELEGRAM_ATTACHMENT_KINDS | {"text"}


class TelegramIngressDenied(ValueError):
    """The update could not be accepted or linked to an authorized chat."""


def _id(value, *, minimum: int = 1) -> int:
    # JSON booleans and strings are not Telegram numeric IDs.
    if type(value) is not int or not minimum <= value <= TELEGRAM_MAX_ID:
        raise TelegramIngressDenied("Invalid Telegram identity")
    return value


@dataclass(frozen=True)
class TelegramBinding:
    owner_id: str
    session_id: str
    incarnation_id: str | None = None
    linked_at: int | None = None
    link_id: str | None = None


class TelegramBindingLookup(Protocol):
    def get(self, key: tuple[int, int, int | None]) -> TelegramBinding | None: ...


TELEGRAM_TEXT_DOCUMENT_BYTES = 32 * 1024
_DOCUMENT_ID = re.compile(r"[A-Za-z0-9_-]{1,512}")
_TEXT_DOCUMENT_TYPES = {
    ".txt": {"text/plain", "application/octet-stream"},
    ".md": {"text/plain", "text/markdown", "application/octet-stream"},
}


TELEGRAM_IMAGE_DOCUMENT_BYTES = MAX_IMPORTED_IMAGE_BYTES
_IMAGE_DOCUMENT_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}


@dataclass(frozen=True)
class TelegramTextDocument:
    file_id: str = field(repr=False)
    unique_id: str = field(repr=False)
    size: int
    suffix: str



@dataclass(frozen=True)
class TelegramImageDocument:
    file_id: str = field(repr=False)
    unique_id: str = field(repr=False)
    size: int
    suffix: str

@dataclass(frozen=True)
class TelegramPhoto:
    file_id: str = field(repr=False)
    unique_id: str = field(repr=False)
    size: int | None
    width: int
    height: int


def _input_photo(variants) -> TelegramPhoto | None:
    """Choose one safe Bot API PhotoSize, independent of array order."""
    if not isinstance(variants, list) or not 1 <= len(variants) <= 16:
        return None
    eligible = []
    for item in variants:
        if not isinstance(item, dict):
            continue
        file_id, unique_id = item.get("file_id"), item.get("file_unique_id")
        width, height, size = item.get("width"), item.get("height"), item.get("file_size")
        if (
            not isinstance(file_id, str) or not _DOCUMENT_ID.fullmatch(file_id)
            or not isinstance(unique_id, str) or not _DOCUMENT_ID.fullmatch(unique_id)
            or type(width) is not int or not 1 <= width <= MAX_IMAGE_EDGE
            or type(height) is not int or not 1 <= height <= MAX_IMAGE_EDGE
            or (size is not None and (type(size) is not int or not 1 <= size <= MAX_IMPORTED_IMAGE_BYTES))
        ):
            continue
        eligible.append(TelegramPhoto(file_id, unique_id, size, width, height))
    return max(eligible, key=lambda photo: (
        photo.width * photo.height, photo.size is not None, photo.size or 0, photo.unique_id, photo.file_id,
    ), default=None)


def _input_document(value) -> TelegramTextDocument | TelegramImageDocument | None:
    if type(value) is not dict:
        return None
    name, mime = value.get("file_name"), value.get("mime_type")
    suffix = "." + name.rsplit(".", 1)[-1].lower() if isinstance(name, str) and "." in name else ""
    if not isinstance(mime, str):
        return None
    if suffix in _TEXT_DOCUMENT_TYPES and mime in _TEXT_DOCUMENT_TYPES[suffix]:
        cls, limit = TelegramTextDocument, TELEGRAM_TEXT_DOCUMENT_BYTES
    elif suffix in _IMAGE_DOCUMENT_TYPES and mime == _IMAGE_DOCUMENT_TYPES[suffix]:
        cls, limit = TelegramImageDocument, TELEGRAM_IMAGE_DOCUMENT_BYTES
    else:
        return None
    file_id, unique_id, size = value.get("file_id"), value.get("file_unique_id"), value.get("file_size")
    if (
        not isinstance(file_id, str) or not _DOCUMENT_ID.fullmatch(file_id)
        or not isinstance(unique_id, str) or not _DOCUMENT_ID.fullmatch(unique_id)
        or type(size) is not int or not 1 <= size <= limit
    ):
        return None
    return cls(file_id, unique_id, size, suffix)


@dataclass(frozen=True)
class TelegramInbound:
    bot_id: int
    update_id: int
    sender_id: int
    chat_id: int
    thread_id: int | None
    message_id: int
    message_date: int
    kind: Literal["text", "document", "photo", "callback", "link_status", "link_help", "turn_status", "unsupported_document"]
    content: str = field(repr=False)
    callback_id: str | None = field(repr=False)
    binding: TelegramBinding
    attachment: TelegramTextDocument | TelegramImageDocument | TelegramPhoto | None = field(default=None, repr=False)
    reply_message: tuple[int, int] | None = field(default=None, repr=False)
    _proof: object = field(default=None, repr=False, compare=False)


_INBOUND_PROOF = object()


def _inbound_signature(update: TelegramInbound) -> tuple:
    return (
        _INBOUND_PROOF, update.bot_id, update.update_id, update.sender_id, update.chat_id,
        update.thread_id, update.message_id, update.message_date, update.kind,
        update.content, update.callback_id, update.binding, update.attachment, update.reply_message,
    )


def require_telegram_inbound(value: TelegramInbound) -> None:
    proof = getattr(value, "_proof", None)
    if (
        not isinstance(value, TelegramInbound) or not isinstance(proof, tuple)
        or not proof or proof[0] is not _INBOUND_PROOF or proof != _inbound_signature(value)
    ):
        raise TelegramIngressDenied("A verified Telegram update is required")


_PAIRING_COMMAND = re.compile(r"/start ([A-Za-z0-9_-]{43})")
_START_CONTROL = re.compile(r"/start(?:@[A-Za-z0-9_]{5,32})?(?=\s|$)", re.IGNORECASE)
_TURN_STATUS_CONTROL = re.compile(r"/turnstatus(?:@[A-Za-z0-9_]{5,32})?(?=\s|$)", re.IGNORECASE)
_LINK_COMMAND_CONTROL = re.compile(r"/(?:help|status)(?:@[A-Za-z0-9_]{5,32})?(?=\s|$)", re.IGNORECASE)
_CANCEL_CONTROL = re.compile(r"/cancel(?:@[A-Za-z0-9_]{5,32})?\s*", re.IGNORECASE)
_BOT_COMMAND = re.compile(r"/[A-Za-z0-9_]{1,32}(?:@[A-Za-z0-9_]{5,32})?(?=\s|$)")
_PAIRING_PROOF = object()


@dataclass(frozen=True)
class TelegramPairingClaim:
    bot_id: int
    sender_id: int
    code: str = field(repr=False)
    _proof: object = field(default=None, repr=False, compare=False)


def require_telegram_pairing_claim(claim: TelegramPairingClaim) -> None:
    proof = getattr(claim, "_proof", None)
    if (
        not isinstance(claim, TelegramPairingClaim) or not isinstance(proof, tuple)
        or len(proof) != 4 or proof[0] is not _PAIRING_PROOF
        or proof[1:] != (claim.bot_id, claim.sender_id, claim.code)
    ):
        raise TelegramIngressDenied("A verified Telegram pairing update is required")


def _authenticate_webhook(presented_secret: str | None, configured_secret: str) -> None:
    if (
        not isinstance(configured_secret, str) or not _SECRET.fullmatch(configured_secret)
        or not isinstance(presented_secret, str) or not _SECRET.fullmatch(presented_secret)
        or not compare_digest(configured_secret, presented_secret)
    ):
        raise TelegramIngressDenied("Telegram webhook authentication failed")


def read_telegram_pairing_claim(
    update: dict, *, bot_id: int, presented_secret: str | None, configured_secret: str,
) -> TelegramPairingClaim | None:
    """Read only an authenticated private deep-link command, never a turn."""
    _authenticate_webhook(presented_secret, configured_secret)
    return _read_pairing_command(update, bot_id=bot_id)


def _read_pairing_command(update: dict, *, bot_id: int) -> TelegramPairingClaim | None:
    if type(update) is not dict:
        raise TelegramIngressDenied("Invalid Telegram update")
    message = update.get("message")
    text = message.get("text") if type(message) is dict else None
    match = _PAIRING_COMMAND.fullmatch(text) if type(text) is str else None
    if match is None:
        return None
    _id(update.get("update_id"), minimum=0)
    _id(message.get("message_id"))
    sender, chat = message.get("from"), message.get("chat")
    if (
        update.get("callback_query") is not None
        or type(sender) is not dict or sender.get("is_bot") is not False
        or type(chat) is not dict or chat.get("type") != "private"
        or message.get("message_thread_id") is not None
        or "sender_chat" in message or "forward_origin" in message
        or type(message.get("date")) is not int or message["date"] <= 0
    ):
        raise TelegramIngressDenied("Pairing requires a direct Telegram message in the private chat")
    sender_id = _id(sender.get("id"))
    if _id(chat.get("id")) != sender_id:
        raise TelegramIngressDenied("Telegram private chat identity does not match its sender")
    bot_id = _id(bot_id)  # This comes from the verified bot installation.
    return TelegramPairingClaim(bot_id, sender_id, match[1], (_PAIRING_PROOF, bot_id, sender_id, match[1]))


def accept_telegram_update(
    update: dict, *, bot_id: int, presented_secret: str | None, configured_secret: str,
    bindings: TelegramBindingLookup,
) -> TelegramInbound | None:
    """Accept an exact (sender, chat, thread) match, never a looser default.

    A callback is untrusted data until a later dispatcher checks it against a
    server-issued, owner/session-bound approval. Updates unsupported by this
    adapter can be acknowledged and ignored after authentication.
    """
    _authenticate_webhook(presented_secret, configured_secret)
    return _accept_bot_update(update, bot_id=bot_id, bindings=bindings)


def _has_native_command_prefix(content: str, entities) -> bool:
    match = _BOT_COMMAND.match(content)
    if match is None or not isinstance(entities, list) or len(entities) > 128:
        return False
    # This prefix is strictly ASCII, so its Python length is also the
    # Telegram MessageEntity length in UTF-16 code units.
    return any(
        isinstance(entity, dict) and entity.get("type") == "bot_command"
        and type(entity.get("offset")) is int and entity["offset"] == 0
        and type(entity.get("length")) is int and entity["length"] == match.end()
        for entity in entities
    )


def _private_status_reply(message: dict, actor: int, message_id: int) -> tuple[int, int] | None:
    original = message.get("reply_to_message")
    if (type(original) is not dict or "external_reply" in message or "sender_chat" in original
            or original.get("message_thread_id") is not None):
        return None
    actor_data, chat = original.get("from"), original.get("chat")
    if (type(actor_data) is not dict or actor_data.get("is_bot") is not False
            or type(actor_data.get("id")) is not int or actor_data["id"] != actor
            or type(chat) is not dict or chat.get("type") != "private"
            or type(chat.get("id")) is not int or chat["id"] != actor):
        return None
    original_id, original_date = original.get("message_id"), original.get("date")
    if (type(original_id) is not int or not 1 <= original_id <= TELEGRAM_MAX_ID or original_id == message_id
            or type(original_date) is not int or not 1 <= original_date <= message["date"]):
        return None
    return original_id, original_date


def _accept_bot_update(
    update: dict, *, bot_id: int, bindings: TelegramBindingLookup,
    private_status_binding: Callable[[tuple[int, int, int | None]], TelegramBinding | None] | None = None,
    notify_unsupported_document: bool = False,
) -> TelegramInbound | None:
    if type(update) is not dict:
        raise TelegramIngressDenied("Invalid Telegram update")

    update_id = _id(update.get("update_id"), minimum=0)
    message, callback = update.get("message"), update.get("callback_query")
    if message is not None and callback is not None:
        raise TelegramIngressDenied("Ambiguous Telegram update")
    if message is None and callback is None:
        return None
    attachment = None
    if callback is not None:
        if type(callback) is not dict or "inline_message_id" in callback:
            raise TelegramIngressDenied("Unsupported Telegram callback source")
        message = callback.get("message")
        sender = callback.get("from")
        kind = "callback"
        content = callback.get("data")
        callback_id = callback.get("id")
        if (
            not isinstance(callback_id, str) or not 1 <= len(callback_id) <= 128
            or not isinstance(content, str) or not 1 <= len(content) <= 64
        ):
            raise TelegramIngressDenied("Invalid Telegram callback data")
    else:
        if type(message) is not dict:
            raise TelegramIngressDenied("Invalid Telegram message")
        sender = message.get("from")
        kind = "text"
        content = message.get("text")
        if content is None and "document" in message and "photo" in message:
            raise TelegramIngressDenied("Ambiguous Telegram attachment")
        if content is None and "media_group_id" in message and ("document" in message or "photo" in message):
            return None  # No album batching: never launch a turn per member.
        if content is None and "document" in message:
            attachment = _input_document(message["document"])
            if attachment is not None:
                kind = "document"
                content = message.get("caption") or (
                    "Describe the attached image." if isinstance(attachment, TelegramImageDocument)
                    else "Please use the attached text as reference."
                )
            elif notify_unsupported_document:
                document = message["document"]
                if type(document) is dict and all(
                    isinstance(document.get(field), str) and _DOCUMENT_ID.fullmatch(document[field])
                    for field in ("file_id", "file_unique_id")
                ):
                    # A receipt carries neither the uploader's metadata nor their caption.
                    kind, content = "unsupported_document", "Unsupported Telegram document"
        elif content is None and "photo" in message:
            attachment = _input_photo(message["photo"])
            if attachment is not None:
                kind = "photo"
                content = message.get("caption") or "Describe the attached image."
        if kind == "text" and type(content) is str and _START_CONTROL.match(content):
            return None  # Even obsolete or malformed enrollment controls stay out of chat.
        if kind == "text" and type(content) is str and _CANCEL_CONTROL.fullmatch(content):
            return None  # Telegram has no cancel handler; never forward this control as chat.
        callback_id = None

    # Telegram's InaccessibleMessage variant has date == 0. Do not let
    # obsolete or inaccessible messages deliver even an otherwise valid click.
    if type(message) is not dict or type(message.get("date")) is not int or message["date"] <= 0:
        raise TelegramIngressDenied("Invalid Telegram message")
    chat = message.get("chat")
    if type(sender) is not dict or sender.get("is_bot") is not False or type(chat) is not dict:
        raise TelegramIngressDenied("Invalid Telegram sender")
    if "sender_chat" in message and kind != "callback":
        raise TelegramIngressDenied("Telegram anonymous senders cannot be linked")
    sender_id = _id(sender.get("id"))
    chat_id = _id(chat.get("id"), minimum=-TELEGRAM_MAX_ID)
    chat_kind = chat.get("type")
    if chat_kind == "private":
        if chat_id != sender_id:
            raise TelegramIngressDenied("Telegram private chat identity does not match its sender")
    elif chat_kind not in ("group", "supergroup") or chat_id >= 0:
        raise TelegramIngressDenied("Unsupported Telegram chat type")

    thread_id = message.get("message_thread_id")
    if thread_id is not None:
        thread_id = _id(thread_id)
    if kind == "unsupported_document" and (chat_kind != "private" or thread_id is not None):
        return None
    command = kind == "text" and isinstance(content, str) and _has_native_command_prefix(content, message.get("entities"))
    turn_status_control = kind == "text" and isinstance(content, str) and _TURN_STATUS_CONTROL.match(content)
    if turn_status_control and (
        not command or content.rstrip() != "/turnstatus" or chat_kind != "private" or thread_id is not None
    ):
        return None  # Malformed status controls must never become prompts.
    link_control = kind == "text" and isinstance(content, str) and _LINK_COMMAND_CONTROL.match(content)
    if link_control and (
        not command or content.rstrip() not in ("/status", "/help")
        or chat_kind != "private" or thread_id is not None
    ):
        return None  # Malformed link controls must never become prompts.
    key = (sender_id, chat_id, thread_id)
    if (
        command and content.rstrip() in ("/status", "/help") and private_status_binding is not None
        and chat_kind == "private" and thread_id is None
    ):
        kind = "link_help" if content.rstrip() == "/help" else "link_status"
        binding = private_status_binding(key)
    else:
        binding = bindings.get(key)
    if (
        not isinstance(binding, TelegramBinding)
        or not isinstance(binding.owner_id, str) or not binding.owner_id.strip()
        or not isinstance(binding.session_id, str) or not binding.session_id.strip()
    ):
        raise TelegramIngressDenied("Telegram sender, chat or thread is not linked")
    message_id = _id(message.get("message_id"))
    reply_message = None
    if turn_status_control:
        reply_message = _private_status_reply(message, sender_id, message_id)
        if reply_message is None:
            return None
        kind = "turn_status"
    if command and kind == "text":
        return None  # Other bot commands have no registered handler.
    if kind != "callback":
        if content is None:  # Unsupported media is not forwarded.
            return None
        if not isinstance(content, str) or not 1 <= len(content) <= _MAX_TEXT or not content.strip():
            raise TelegramIngressDenied("Invalid Telegram message text")
    try:
        content_size = len(content.encode("utf-8"))
    except UnicodeEncodeError:
        raise TelegramIngressDenied("Invalid Telegram message encoding") from None
    if kind == "callback" and content_size > 64:
        raise TelegramIngressDenied("Invalid Telegram callback data")
    accepted = TelegramInbound(
        _id(bot_id), update_id, sender_id, chat_id, thread_id, message_id, message["date"],
        kind, content, callback_id, binding, attachment, reply_message,
    )
    # Proof binds the exact accepted transport data, not a reconstructed
    # identity or a modified browser/client object.
    object.__setattr__(accepted, "_proof", _inbound_signature(accepted))
    return accepted


_POLL_PROOF = object()


@dataclass(frozen=True)
class TelegramPolledUpdate:
    bot_id: int
    update_id: int
    _payload: bytes = field(repr=False)
    _proof: object = field(default=None, repr=False, compare=False)


def _seal_bot_api_poll_results(bot_id: int, items: list, limit: int) -> tuple[TelegramPolledUpdate, ...]:
    """Called only after a successful authenticated Bot API getUpdates."""
    _id(bot_id)
    if type(items) is not list or len(items) > limit:
        raise TelegramIngressDenied("Invalid Telegram poll result")
    updates = []
    previous = -1
    for raw in items:
        if type(raw) is not dict:
            raise TelegramIngressDenied("Invalid Telegram poll result")
        update_id = _id(raw.get("update_id"), minimum=0)
        if update_id <= previous:
            raise TelegramIngressDenied("Telegram poll results are not strictly ordered")
        payload = json.dumps(raw, separators=(",", ":")).encode("ascii")
        updates.append(TelegramPolledUpdate(
            bot_id, update_id, payload, (_POLL_PROOF, bot_id, update_id, payload),
        ))
        previous = update_id
    return tuple(updates)


def require_telegram_polled_update(value: TelegramPolledUpdate) -> None:
    proof = getattr(value, "_proof", None)
    if (
        not isinstance(value, TelegramPolledUpdate) or not isinstance(proof, tuple)
        or len(proof) != 4 or proof[0] is not _POLL_PROOF
        or proof[1:] != (value.bot_id, value.update_id, value._payload)
    ):
        raise TelegramIngressDenied("A verified Telegram Bot API poll result is required")


def _unpack_poll_result(value: TelegramPolledUpdate) -> dict:
    require_telegram_polled_update(value)
    return json.loads(value._payload)


def read_polled_pairing_claim(value: TelegramPolledUpdate) -> TelegramPairingClaim | None:
    return _read_pairing_command(_unpack_poll_result(value), bot_id=value.bot_id)


def accept_polled_update(
    value: TelegramPolledUpdate, *, bindings: TelegramBindingLookup,
    private_status_binding: Callable[[tuple[int, int, int | None]], TelegramBinding | None] | None = None,
    notify_unsupported_document: bool = False,
) -> TelegramInbound | None:
    return _accept_bot_update(
        _unpack_poll_result(value), bot_id=value.bot_id, bindings=bindings,
        private_status_binding=private_status_binding, notify_unsupported_document=notify_unsupported_document,
    )
