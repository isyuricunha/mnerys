"""Small, fixed-origin transport for normal Telegram Bot API messages.

The token is part of Telegram's URL path. Keep this transport out of generic
HTTP request loggers; no error includes the path, response body or message text.
A lost send acknowledgement is not a signal to send the message again.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from http.client import HTTPException, HTTPSConnection
import json
import re
from time import monotonic
from typing import Any

from src.telegram_ingress import (
    TELEGRAM_MAX_ID, TelegramIngressDenied, TelegramPolledUpdate, _seal_bot_api_poll_results,
)


_TOKEN = re.compile(r"([1-9][0-9]{0,15}):[A-Za-z0-9_-]{1,128}")
_RESPONSE_LIMIT = 256 * 1024
_TIMEOUT = 8


class TelegramDeliveryError(RuntimeError):
    """The operation did not produce a confirmed matching Telegram receipt."""


class TelegramDeliveryUnknown(TelegramDeliveryError):
    """Transport failed or returned ambiguous evidence. Do not resend blindly."""


class TelegramDeliveryRejected(TelegramDeliveryError):
    """Telegram explicitly rejected the requested operation."""

    def __init__(self, message: str, *, status_code: int):
        self.status_code = status_code
        super().__init__(message)


class TelegramRateLimited(TelegramDeliveryRejected):
    def __init__(self, retry_after: int):
        self.retry_after = retry_after
        super().__init__("Telegram temporarily rate limited the request", status_code=429)


_MESSAGE_PROOF = object()


@dataclass(frozen=True)
class TelegramMessageReceipt:
    bot_id: int
    chat_id: int
    message_id: int
    thread_id: int | None = None
    review_id: str | None = field(default=None, repr=False, compare=False)
    _proof: object = field(default=None, repr=False, compare=False)


def require_telegram_message_receipt(receipt: TelegramMessageReceipt) -> None:
    if not isinstance(receipt, TelegramMessageReceipt) or receipt._proof != (
        _MESSAGE_PROOF, receipt.bot_id, receipt.chat_id, receipt.message_id, receipt.thread_id, receipt.review_id,
    ):
        raise ValueError("A confirmed Telegram message receipt is required")


def _numeric_id(value: Any, *, signed: bool = False) -> int:
    minimum = -TELEGRAM_MAX_ID if signed else 1
    if type(value) is not int or not minimum <= value <= TELEGRAM_MAX_ID or value == 0:
        raise ValueError("Invalid Telegram numeric identifier")
    return value


def _text(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 4096:
        raise ValueError("Invalid Telegram message length")
    try:
        units = len(value.encode("utf-16-le")) // 2
    except UnicodeEncodeError:
        raise ValueError("Invalid Telegram message encoding") from None
    if units > 4096:
        raise ValueError("Invalid Telegram message length")
    return value


def _send_https(path: str, body: bytes, *, timeout: int = _TIMEOUT) -> tuple[int, bytes]:
    """Use the standard TLS verifier, no proxies, redirects or HTTP auto-logs."""
    conn = HTTPSConnection("api.telegram.org", timeout=timeout)
    deadline = monotonic() + timeout
    try:
        conn.request("POST", path, body, {"Content-Type": "application/json", "Accept-Encoding": "identity"})
        reply = conn.getresponse()
        if reply.getheader("Content-Encoding", "identity").lower() != "identity":
            raise TelegramDeliveryUnknown("Telegram returned an unsupported response encoding")
        buffer = bytearray()
        while True:
            part = reply.read1(min(16384, _RESPONSE_LIMIT + 1 - len(buffer)))
            if monotonic() > deadline:
                raise TelegramDeliveryUnknown("Telegram delivery was not confirmed before the deadline")
            if not part:
                return reply.status, bytes(buffer)
            buffer.extend(part)
            if len(buffer) > _RESPONSE_LIMIT:
                raise TelegramDeliveryUnknown("Telegram returned an oversized response")
    except (HTTPException, OSError):
        raise TelegramDeliveryUnknown("Telegram delivery could not be confirmed") from None
    finally:
        conn.close()


class TelegramBotApi:
    def __init__(self, token: str, *, transport: Callable[[str, bytes], tuple[int, bytes]] | None = None):
        match = _TOKEN.fullmatch(token) if isinstance(token, str) else None
        if match is None:
            raise ValueError("Invalid Telegram bot credential")
        self.bot_id = _numeric_id(int(match[1]))
        self._path = "/bot" + token + "/"
        self._transport = transport

    def _request(self, method: str, payload: dict, *, result_type: type = dict, timeout: int = _TIMEOUT):
        try:
            path, body = self._path + method, json.dumps(payload).encode("ascii")
            if self._transport is None:
                status, raw = _send_https(path, body, timeout=timeout)
            else:
                status, raw = self._transport(path, body)
            if len(raw) > _RESPONSE_LIMIT:
                raise TelegramDeliveryUnknown("Telegram returned an oversized response")
            result = json.loads(raw)
        except (ValueError, RecursionError, HTTPException, OSError):
            raise TelegramDeliveryUnknown("Telegram delivery could not be confirmed") from None
        if not isinstance(result, dict):
            raise TelegramDeliveryUnknown("Telegram returned an invalid API response")
        if status == 200 and result.get("ok") is True and isinstance(result.get("result"), result_type):
            return result["result"]
        if result.get("ok") is False and type(status) is int and 400 <= status < 500 and result.get("error_code") == status:
            params = result.get("parameters")
            after = params.get("retry_after") if isinstance(params, dict) else None
            if status == 429 and type(after) is int and 1 <= after <= 86400:
                raise TelegramRateLimited(after)
            raise TelegramDeliveryRejected(f"Telegram rejected the request (HTTP {status})", status_code=status)
        raise TelegramDeliveryUnknown("Telegram did not confirm the operation")

    def verify_identity(self) -> str:
        bot = self._request("getMe", {})
        name = bot.get("username")
        if (
            type(bot.get("id")) is not int or bot["id"] != self.bot_id or bot.get("is_bot") is not True
            or not isinstance(name, str) or re.fullmatch(r"[A-Za-z0-9_]{5,32}", name) is None
        ):
            raise TelegramDeliveryUnknown("Telegram did not confirm the configured bot identity")
        return name

    def verify_polling_available(self) -> None:
        webhook = self._request("getWebhookInfo", {}).get("url")
        if not isinstance(webhook, str):
            raise TelegramDeliveryUnknown("Telegram did not confirm the bot transport mode")
        if webhook:
            raise TelegramDeliveryRejected("Telegram polling requires a bot without a webhook", status_code=409)

    def get_updates(
        self, *, next_offset: int | None, limit: int = 4, wait_seconds: int = 15,
    ) -> tuple[TelegramPolledUpdate, ...]:
        """Authenticated long poll. The caller, not this transport, advances offset."""
        if next_offset is not None and (
            type(next_offset) is not int or not 0 <= next_offset <= TELEGRAM_MAX_ID + 1
        ):
            raise ValueError("Invalid Telegram update offset")
        if type(limit) is not int or not 1 <= limit <= 32:
            raise ValueError("Invalid Telegram poll batch limit")
        if type(wait_seconds) is not int or not 1 <= wait_seconds <= 20:
            raise ValueError("Invalid Telegram poll timeout")
        payload = {
            "timeout": wait_seconds, "limit": limit, "allowed_updates": ["message", "callback_query"],
        }
        if next_offset is not None:
            payload["offset"] = next_offset
        raw = self._request("getUpdates", payload, result_type=list, timeout=wait_seconds + _TIMEOUT)
        try:
            updates = _seal_bot_api_poll_results(self.bot_id, raw, limit)
        except (TelegramIngressDenied, ValueError, RecursionError):
            raise TelegramDeliveryUnknown("Telegram returned an invalid update sequence") from None
        if next_offset is not None and updates and updates[0].update_id < next_offset:
            raise TelegramDeliveryUnknown("Telegram returned updates before the requested offset")
        return updates

    def _message_receipt(
        self, result: dict, chat_id: int, thread_id: int | None, expected_message_id: int | None = None,
        *, review_id: str | None = None,
    ) -> TelegramMessageReceipt:
        chat = result.get("chat")
        try:
            remote_chat = _numeric_id(chat.get("id") if isinstance(chat, dict) else None, signed=True)
            message_id = _numeric_id(result.get("message_id"))
            remote_thread = result.get("message_thread_id")
            if remote_thread is not None:
                _numeric_id(remote_thread)
        except ValueError:
            raise TelegramDeliveryUnknown("Telegram returned an invalid message receipt") from None
        if (
            remote_chat != chat_id or remote_thread != thread_id
            or (expected_message_id is not None and message_id != expected_message_id)
        ):
            raise TelegramDeliveryUnknown("Telegram did not confirm the requested message destination")
        return TelegramMessageReceipt(
            self.bot_id, chat_id, message_id, thread_id, review_id,
            (_MESSAGE_PROOF, self.bot_id, chat_id, message_id, thread_id, review_id),
        )

    def send_text(
        self, chat_id: int, text: str, *, thread_id: int | None = None, reply_to: int | None = None,
    ) -> TelegramMessageReceipt:
        payload = {
            "chat_id": _numeric_id(chat_id, signed=True), "text": _text(text),
            "link_preview_options": {"is_disabled": True},
        }
        if thread_id is not None:
            payload["message_thread_id"] = _numeric_id(thread_id)
        if reply_to is not None:
            payload["reply_parameters"] = {"message_id": _numeric_id(reply_to)}
        return self._message_receipt(self._request("sendMessage", payload), chat_id, thread_id)

    def send_notes_approval_card(
        self, chat_id: int, *, allow_code: str, deny_code: str, review_id: str,
    ) -> TelegramMessageReceipt:
        _numeric_id(chat_id)
        if (
            not isinstance(allow_code, str) or re.fullmatch(r"[A-Za-z0-9_-]{43}", allow_code) is None
            or not isinstance(deny_code, str) or re.fullmatch(r"[A-Za-z0-9_-]{43}", deny_code) is None
            or allow_code == deny_code or not isinstance(review_id, str) or re.fullmatch(r"[a-f0-9]{32}", review_id) is None
        ):
            raise ValueError("Invalid opaque Telegram approval controls")
        message = self._request("sendMessage", {
            "chat_id": chat_id,
            "text": f"Mnerys Notes review {review_id[:8]}. Approve only the exact action you reviewed in Mnerys.",
            "reply_markup": {"inline_keyboard": [[
                {"text": "Allow once", "callback_data": allow_code},
                {"text": "Deny", "callback_data": deny_code},
            ]]},
        })
        return self._message_receipt(message, chat_id, None, review_id=review_id)

    def answer_callback(self, callback_id: str, status: str) -> None:
        if (
            not isinstance(callback_id, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", callback_id) is None
            or status not in {"Accepted", "Denied", "Unavailable"}
        ):
            raise ValueError("Invalid Telegram callback acknowledgement")
        if self._request("answerCallbackQuery", {
            "callback_query_id": callback_id, "text": status,
        }, result_type=bool) is not True:
            raise TelegramDeliveryUnknown("Telegram did not confirm the callback acknowledgement")

    def show_typing(self, chat_id: int) -> None:
        if self._request("sendChatAction", {
            "chat_id": _numeric_id(chat_id), "action": "typing",
        }, result_type=bool) is not True:
            raise TelegramDeliveryUnknown("Telegram did not confirm the typing indicator")

    def edit_text(self, receipt: TelegramMessageReceipt, text: str) -> TelegramMessageReceipt:
        if not isinstance(receipt, TelegramMessageReceipt) or receipt.bot_id != self.bot_id:
            raise ValueError("A message receipt from this Telegram bot is required")
        payload = {
            "chat_id": _numeric_id(receipt.chat_id, signed=True), "message_id": _numeric_id(receipt.message_id),
            "text": _text(text), "link_preview_options": {"is_disabled": True},
        }
        result = self._request("editMessageText", payload)
        return self._message_receipt(result, receipt.chat_id, receipt.thread_id, receipt.message_id)
