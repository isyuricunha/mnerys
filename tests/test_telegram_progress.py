"""Typing lifecycle regressions through the local SQL projection and Bot API adapter."""
import json

import pytest

from src.telegram_bot_api import TelegramBotApi, TelegramRateLimited
from src.telegram_progress import notify_telegram_progress
from src.telegram_reply_target import SqlTelegramReplyTargets
from tests.test_telegram_reply_delivery import BOT, CHAT, NOW, _record, _update, transport


class RevocableBindings:
    def __init__(self, bindings):
        self.current = bindings

    def get(self, key):
        return self.current.get(key)


class RecordsWithAfterRead:
    def __init__(self, records, after_read):
        self.records = records
        self.after_read = after_read

    def read_turn(self, **args):
        turn = self.records.read_turn(**args)
        assert turn["status"] == "running"
        self.after_read()
        return turn


@pytest.mark.parametrize("replacement_generation", [None, "b" * 32], ids=["revoked", "repaired"])
def test_typing_stops_when_private_link_changes_during_turn_read(transport, replacement_generation):
    factory, records = transport
    active, bindings = _update()
    _record(records, active, "Private draft", status="running")
    live = RevocableBindings(bindings)
    posts = []

    def post(path, raw):
        posts.append((path.rsplit("/", 1)[-1], json.loads(raw)))
        return 200, b'{"ok":true,"result":true}'

    api = TelegramBotApi(f"{BOT}:synthetic", transport=post)

    def progress(reader):
        return notify_telegram_progress(
            api=api, bindings=live, records=reader, targets=SqlTelegramReplyTargets(factory), now=NOW,
        )

    def change_route():
        live.current = _update(generation=replacement_generation)[1] if replacement_generation else {}

    assert progress(records) == 1
    assert progress(RecordsWithAfterRead(records, change_route)) == 0
    assert progress(records) == 0
    assert posts == [("sendChatAction", {"chat_id": CHAT, "action": "typing"})]


def test_typing_rate_limit_leaves_pending_reply_untouched(transport):
    factory, records = transport
    active, bindings = _update()
    turn_id = _record(records, active, "Private draft", status="running")
    calls = []

    def post(path, raw):
        calls.append((path.rsplit("/", 1)[-1], json.loads(raw)))
        return 429, b'{"ok":false,"error_code":429,"parameters":{"retry_after":13}}'

    targets = SqlTelegramReplyTargets(factory)
    with pytest.raises(TelegramRateLimited) as rate:
        notify_telegram_progress(
            api=TelegramBotApi(f"{BOT}:synthetic", transport=post), bindings=bindings,
            records=records, targets=targets, now=NOW,
        )
    assert rate.value.retry_after == 13
    assert calls == [("sendChatAction", {"chat_id": CHAT, "action": "typing"})]
    assert targets.running_turn_ids(bot_id=BOT) == [turn_id]
    records.finalize_turn(turn_id=turn_id, owner="alice", status="completed")
    assert targets.ready_turn_ids(bot_id=BOT, now=NOW) == [turn_id]
