"""Fail-closed Telegram webhook acceptance, before the shared Gateway.

This parser does not create sessions, issue Gateway credentials or grant tool
approvals. Its trusted bindings must come from owner-authorized enrollment.
"""

from __future__ import annotations

from dataclasses import dataclass
from hmac import compare_digest
import re
from typing import Literal, Mapping


_SECRET = re.compile(r"[A-Za-z0-9_-]{1,256}")
_MAX_TELEGRAM_ID = (1 << 52) - 1
_MAX_TEXT = 4096


class TelegramIngressDenied(ValueError):
    """The update could not be accepted or linked to an authorized chat."""


def _id(value, *, minimum: int = 1) -> int:
    # JSON booleans and strings are not Telegram numeric IDs.
    if type(value) is not int or not minimum <= value <= _MAX_TELEGRAM_ID:
        raise TelegramIngressDenied("Invalid Telegram identity")
    return value


@dataclass(frozen=True)
class TelegramBinding:
    owner_id: str
    session_id: str


@dataclass(frozen=True)
class TelegramInbound:
    update_id: int
    sender_id: int
    chat_id: int
    thread_id: int | None
    message_id: int
    kind: Literal["text", "callback"]
    content: str
    callback_id: str | None
    binding: TelegramBinding


def accept_telegram_update(
    update: dict, *, presented_secret: str | None, configured_secret: str,
    bindings: Mapping[tuple[int, int, int | None], TelegramBinding],
) -> TelegramInbound | None:
    """Accept an exact (sender, chat, thread) match, never a looser default.

    A callback is untrusted data until a later dispatcher checks it against a
    server-issued, owner/session-bound approval. Updates unsupported by this
    adapter can be acknowledged and ignored after authentication.
    """
    if (
        not isinstance(configured_secret, str) or not _SECRET.fullmatch(configured_secret)
        or not isinstance(presented_secret, str) or not _SECRET.fullmatch(presented_secret)
        or not compare_digest(configured_secret, presented_secret)
    ):
        raise TelegramIngressDenied("Telegram webhook authentication failed")
    if type(update) is not dict:
        raise TelegramIngressDenied("Invalid Telegram update")

    update_id = _id(update.get("update_id"), minimum=0)
    message, callback = update.get("message"), update.get("callback_query")
    if message is not None and callback is not None:
        raise TelegramIngressDenied("Ambiguous Telegram update")
    if message is None and callback is None:
        return None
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
        callback_id = None

    # Telegram's InaccessibleMessage variant has date == 0. Do not let
    # obsolete or inaccessible messages deliver even an otherwise valid click.
    if type(message) is not dict or type(message.get("date")) is not int or message["date"] <= 0:
        raise TelegramIngressDenied("Invalid Telegram message")
    chat = message.get("chat")
    if type(sender) is not dict or sender.get("is_bot") is not False or type(chat) is not dict:
        raise TelegramIngressDenied("Invalid Telegram sender")
    if "sender_chat" in message and kind == "text":
        raise TelegramIngressDenied("Telegram anonymous senders cannot be linked")
    sender_id = _id(sender.get("id"))
    chat_id = _id(chat.get("id"), minimum=-_MAX_TELEGRAM_ID)
    chat_kind = chat.get("type")
    if chat_kind == "private":
        if chat_id != sender_id:
            raise TelegramIngressDenied("Telegram private chat identity does not match its sender")
    elif chat_kind not in ("group", "supergroup") or chat_id >= 0:
        raise TelegramIngressDenied("Unsupported Telegram chat type")

    thread_id = message.get("message_thread_id")
    if thread_id is not None:
        thread_id = _id(thread_id)
    binding = bindings.get((sender_id, chat_id, thread_id))
    if (
        not isinstance(binding, TelegramBinding)
        or not isinstance(binding.owner_id, str) or not binding.owner_id.strip()
        or not isinstance(binding.session_id, str) or not binding.session_id.strip()
    ):
        raise TelegramIngressDenied("Telegram sender, chat or thread is not linked")
    message_id = _id(message.get("message_id"))
    if kind == "text":
        if content is None:  # Future attachment support has its own admission path.
            return None
        if not isinstance(content, str) or not 1 <= len(content) <= _MAX_TEXT or not content.strip():
            raise TelegramIngressDenied("Invalid Telegram message text")
    try:
        content_size = len(content.encode("utf-8"))
    except UnicodeEncodeError:
        raise TelegramIngressDenied("Invalid Telegram message encoding") from None
    if kind == "callback" and content_size > 64:
        raise TelegramIngressDenied("Invalid Telegram callback data")
    return TelegramInbound(
        update_id, sender_id, chat_id, thread_id, message_id, kind, content, callback_id, binding,
    )
