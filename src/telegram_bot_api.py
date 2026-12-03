"""Small, fixed-origin transport for normal Telegram Bot API messages.

The token is part of Telegram's URL path. Keep this transport out of generic
HTTP request loggers; no error includes the path, response body or message text.
A lost send acknowledgement is not a signal to send the message again.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from http.client import HTTPException, HTTPSConnection
import json
import re
from time import monotonic
from typing import Any

from src.telegram_ingress import TELEGRAM_MAX_ID


_TOKEN = re.compile(r"([1-9][0-9]{0,15}):[A-Za-z0-9_-]{1,128}")
_RESPONSE_LIMIT = 256 * 1024
_TIMEOUT = 8


class TelegramDeliveryError(RuntimeError):
    """The operation did not produce a confirmed matching Telegram receipt."""


class TelegramDeliveryUnknown(TelegramDeliveryError):
    """Transport failed or returned ambiguous evidence. Do not resend blindly."""


class TelegramDeliveryRejected(TelegramDeliveryError):
    """Telegram explicitly rejected the requested operation."""


class TelegramRateLimited(TelegramDeliveryRejected):
    def __init__(self, retry_after: int):
        self.retry_after = retry_after
        super().__init__("Telegram temporarily rate limited the request")


@dataclass(frozen=True)
class TelegramMessageReceipt:
    bot_id: int
    chat_id: int
    message_id: int
    thread_id: int | None = None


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


def _send_https(path: str, body: bytes) -> tuple[int, bytes]:
    """Use the standard TLS verifier, no proxies, redirects or HTTP auto-logs."""
    conn = HTTPSConnection("api.telegram.org", timeout=_TIMEOUT)
    deadline = monotonic() + _TIMEOUT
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
        self._transport = transport if transport is not None else _send_https

    def _request(self, method: str, payload: dict) -> dict:
        try:
            status, raw = self._transport(self._path + method, json.dumps(payload).encode("ascii"))
            if len(raw) > _RESPONSE_LIMIT:
                raise TelegramDeliveryUnknown("Telegram returned an oversized response")
            result = json.loads(raw)
        except (ValueError, RecursionError, HTTPException, OSError):
            raise TelegramDeliveryUnknown("Telegram delivery could not be confirmed") from None
        if not isinstance(result, dict):
            raise TelegramDeliveryUnknown("Telegram returned an invalid API response")
        if status == 200 and result.get("ok") is True and isinstance(result.get("result"), dict):
            return result["result"]
        if result.get("ok") is False and type(status) is int and 400 <= status < 500 and result.get("error_code") == status:
            params = result.get("parameters")
            after = params.get("retry_after") if isinstance(params, dict) else None
            if status == 429 and type(after) is int and 1 <= after <= 86400:
                raise TelegramRateLimited(after)
            raise TelegramDeliveryRejected(f"Telegram rejected the request (HTTP {status})")
        raise TelegramDeliveryUnknown("Telegram did not confirm the operation")

    def verify_identity(self) -> None:
        bot = self._request("getMe", {})
        if type(bot.get("id")) is not int or bot["id"] != self.bot_id or bot.get("is_bot") is not True:
            raise TelegramDeliveryUnknown("Telegram did not confirm the configured bot identity")

    def _message_receipt(
        self, result: dict, chat_id: int, thread_id: int | None, expected_message_id: int | None = None,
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
        return TelegramMessageReceipt(self.bot_id, chat_id, message_id, thread_id)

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

    def edit_text(self, receipt: TelegramMessageReceipt, text: str) -> TelegramMessageReceipt:
        if not isinstance(receipt, TelegramMessageReceipt) or receipt.bot_id != self.bot_id:
            raise ValueError("A message receipt from this Telegram bot is required")
        payload = {
            "chat_id": _numeric_id(receipt.chat_id, signed=True), "message_id": _numeric_id(receipt.message_id),
            "text": _text(text), "link_preview_options": {"is_disabled": True},
        }
        result = self._request("editMessageText", payload)
        return self._message_receipt(result, receipt.chat_id, receipt.thread_id, receipt.message_id)
