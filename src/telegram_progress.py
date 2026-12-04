"""Provider-native typing, with no draft/model/tool text sent to Telegram."""
from src.gateway_admission import AdmissionDenied
from src.gateway_turn_records import SqlTurnRecords
from src.telegram_bot_api import TelegramBotApi, TelegramDeliveryError, TelegramRateLimited
from src.telegram_gateway import current_private_delivery_route, telegram_durable_turn_key
from src.telegram_ingress import TelegramBindingLookup
from src.telegram_reply_target import SqlTelegramReplyTargets


def notify_telegram_progress(
    *, api: TelegramBotApi, bindings: TelegramBindingLookup, records: SqlTurnRecords,
    targets: SqlTelegramReplyTargets, now: int,
) -> int:
    visited: set[int] = set()
    confirmed = 0
    for turn_id in targets.running_turn_ids(bot_id=api.bot_id):
        target = targets.get(turn_id)
        if target is None or target.bot_id != api.bot_id or target.chat_id in visited:
            continue
        key, expected_id = telegram_durable_turn_key(target.bot_id, target.update_id, target.link_id)
        if expected_id != turn_id:
            continue
        try:
            current = current_private_delivery_route(
                chat_id=target.chat_id, message_date=target.message_date, link_id=target.link_id,
                bindings=bindings, now=now,
            )
        except AdmissionDenied:
            continue
        turn = records.read_turn(turn_id=turn_id, owner=current.owner_id)
        if (
            turn is None or turn["status"] != "running" or turn["idempotency_key"] != key
            or turn["session_id"] != current.session_id or turn["incarnation_id"] != current.incarnation_id
        ):
            continue
        # Reading the turn and reading the live link are separate operations.
        # Do not publish an activity hint if the link changed during the read.
        if bindings.get((target.chat_id, target.chat_id, None)) != current:
            continue
        visited.add(target.chat_id)
        try:
            api.show_typing(target.chat_id)
        except TelegramRateLimited:
            raise
        except TelegramDeliveryError:
            continue
        confirmed += 1
    return confirmed
