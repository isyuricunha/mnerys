"""Opt-in lifecycle for the private Telegram long-poll connector."""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
import logging
from typing import Any

from sqlalchemy import inspect
from sqlalchemy.exc import SQLAlchemyError

from core.database import (
    GatewayTurn, GatewayTurnEvent, TelegramApprovalCard, TelegramEnrollment, TelegramPollCursor, TelegramReplyDelivery,
    TelegramReplyTarget, TelegramSessionLink,
)

from src.telegram_bot_api import (
    TelegramBotApi, TelegramDeliveryError, TelegramDeliveryRejected, TelegramDeliveryUnknown,
    TelegramRateLimited, TelegramStartupVerificationFailed,
)
from src.telegram_enrollment import SqlTelegramEnrollment
from src.telegram_gateway import is_current_telegram_owner
from src.telegram_poll import run_telegram_poll_cycle
from src.telegram_notes_transport import TelegramNotesTransport
from src.telegram_poll_cursor import SqlTelegramPollCursor
from src.telegram_progress import notify_telegram_progress
from src.telegram_reply_delivery import SqlTelegramReplyDelivery
from src.telegram_reply_target import SqlTelegramReplyTargets
from src.telegram_reply_worker import run_telegram_reply_batch
from src.telegram_turn_status import SqlTelegramTurnStatus


logger = logging.getLogger(__name__)

_STARTUP_VERIFICATION_ATTEMPTS = 3
_STARTUP_RETRY_WINDOW = 30


class TelegramRuntime:
    def __init__(
        self, services: Any, sessions: Callable, load_session: Callable, api: TelegramBotApi,
        *, enable_notes_reviews: bool = False,
    ):
        if getattr(services, "gateway_turn_records", None) is None:
            raise ValueError("Telegram requires durable Gateway turns")
        self._services, self._api, self._load_session = services, api, load_session
        self._sessions = sessions
        self.enrollment = SqlTelegramEnrollment(
            sessions, api.bot_id, owner_active=lambda owner: is_current_telegram_owner(services, owner),
        )
        self._cursor = SqlTelegramPollCursor(sessions, api.bot_id)
        self._receipts = SqlTelegramReplyDelivery(sessions)
        self._targets = SqlTelegramReplyTargets(sessions)
        self._turn_statuses = SqlTelegramTurnStatus(sessions)
        self.notes_reviews = TelegramNotesTransport(services, sessions, load_session, api) if enable_notes_reviews else None
        self.username: str | None = None
        self._running = False

    def _verify_schema(self) -> None:
        with self._sessions() as db:
            schema = inspect(db.connection())
            for model in (
                GatewayTurn, GatewayTurnEvent, TelegramEnrollment, TelegramPollCursor,
                TelegramReplyDelivery, TelegramReplyTarget, TelegramSessionLink,
                *((TelegramApprovalCard,) if self.notes_reviews is not None else ()),
            ):
                table = model.__table__
                if not schema.has_table(table.name) or not set(table.columns.keys()) <= {
                    column["name"] for column in schema.get_columns(table.name)
                }:
                    raise ValueError("Telegram database schema is not ready")

    async def run(self) -> None:
        """Validate opt-in credentials before any polling or owner enrollment."""
        if self._running:
            raise RuntimeError("Telegram runtime is already active")
        # Reserve the runtime before the first await. The public username
        # signals verified readiness, not ownership of the startup attempt.
        self._running = True
        try:
            await self._run_lifecycle()
        finally:
            self._running = False

    async def _verify_startup_transport(self) -> str:
        # These are read-only checks. Do not resume enrollment, polling or
        # delivery until both checks pass in a single attempt.
        loop = asyncio.get_running_loop()
        retry_until = loop.time() + _STARTUP_RETRY_WINDOW
        for attempt in range(1, _STARTUP_VERIFICATION_ATTEMPTS + 1):
            try:
                username = await asyncio.to_thread(self._api.verify_identity)
                await asyncio.to_thread(self._api.verify_polling_available)
                return username
            except TelegramStartupVerificationFailed:
                raise
            except (TelegramRateLimited, TelegramDeliveryUnknown) as exc:
                pause = max(2 ** (attempt - 1), exc.retry_after if isinstance(exc, TelegramRateLimited) else 0)
                if attempt == _STARTUP_VERIFICATION_ATTEMPTS or loop.time() + pause >= retry_until:
                    raise
                await asyncio.sleep(pause)
                if loop.time() >= retry_until:
                    raise
        raise AssertionError("Telegram startup verification requires at least one attempt")

    async def _run_lifecycle(self) -> None:
        try:
            await asyncio.to_thread(self._verify_schema)
            username = await self._verify_startup_transport()
        except (TelegramDeliveryError, SQLAlchemyError, ValueError) as exc:
            logger.warning("Telegram could not start (%s); no connector was changed", type(exc).__name__)
            return

        self.username = username
        tasks = [
            asyncio.create_task(self._poll_updates(), name="telegram-inbound"),
            asyncio.create_task(self._deliver_replies(), name="telegram-outbound"),
            asyncio.create_task(self._show_progress(), name="telegram-progress"),
        ]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            self.username = None
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _poll_updates(self) -> None:
        backoff = 1
        while True:
            try:
                cycle = await run_telegram_poll_cycle(
                    self._services, api=self._api, cursor=self._cursor,
                    enrollment=self.enrollment, load_session=self._load_session,
                    on_approval_callback=self.notes_reviews.handle_callback if self.notes_reviews is not None else None,
                    turn_statuses=self._turn_statuses,
                )
            except TelegramRateLimited as exc:
                await asyncio.sleep(exc.retry_after)
                continue
            except TelegramDeliveryRejected as exc:
                if exc.status_code in {401, 403, 409}:
                    logger.warning("Telegram polling stopped because the bot connection was rejected (HTTP %d)",
                                   exc.status_code)
                    return
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)
                continue
            except Exception as exc:
                # Never log third-party response content, token paths, or raw updates.
                logger.warning("Telegram polling interrupted (%s)", type(exc).__name__)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)
                continue
            backoff = 1
            if cycle.paused or not cycle.handled:
                await asyncio.sleep(1)

    async def _deliver_replies(self) -> None:
        backoff = 1
        while True:
            try:
                await run_telegram_reply_batch(
                    api=self._api, bindings=self.enrollment, records=self._services.gateway_turn_records,
                    targets=self._targets, receipts=self._receipts,
                )
            except Exception as exc:
                logger.warning("Telegram reply processing interrupted (%s)", type(exc).__name__)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)
            else:
                backoff = 1
                await asyncio.sleep(1)


    async def _show_progress(self) -> None:
        import time

        while True:
            try:
                await asyncio.to_thread(
                    notify_telegram_progress, api=self._api, bindings=self.enrollment,
                    records=self._services.gateway_turn_records, targets=self._targets, now=int(time.time()),
                )
            except TelegramRateLimited as exc:
                await asyncio.sleep(exc.retry_after)
                continue
            except Exception:
                # Progress is ephemeral. Its failure must never stop the
                # durable conversation or retry a visible message.
                pass
            await asyncio.sleep(4)


def configured_telegram_runtime(
    environ: Mapping[str, str], *, services: Any, sessions: Callable, load_session: Callable,
    authenticated: bool, bot_factory: Callable[[str], TelegramBotApi] = TelegramBotApi,
) -> TelegramRuntime | None:
    """No lookup, file read, or Bot API call when Telegram is disabled."""
    if environ.get("MNERYS_TELEGRAM_ENABLED") != "1":
        return None
    if not authenticated or environ.get("WEB_CONCURRENCY", "1").strip() != "1":
        raise ValueError("Telegram requires browser authentication and a single Gateway process")
    token = environ.get("MNERYS_TELEGRAM_BOT_TOKEN")
    if not token:
        raise ValueError("A dedicated Telegram bot credential is required")
    return TelegramRuntime(
        services, sessions, load_session, bot_factory(token),
        enable_notes_reviews=(
            environ.get("MNERYS_TELEGRAM_NOTE_APPROVALS_ENABLED") == "1"
            and environ.get("MNERYS_M21_WEB_NATIVE_NOTES_ROUTING") == "1"
        ),
    )
