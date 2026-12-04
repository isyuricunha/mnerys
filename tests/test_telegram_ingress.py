"""Synthetic Telegram Bot API shapes; no bot credentials or network."""
import pytest

from src.telegram_ingress import TelegramBinding, TelegramIngressDenied, accept_telegram_update


@pytest.fixture
def binding():
    return TelegramBinding("alice", "canonical-session")


def _message(sender=3, chat=3, kind="private", thread=None):
    return {
        "update_id": 99,
        "message": {
            "message_id": 1, "date": 2, "from": {"id": sender, "is_bot": False},
            "chat": {"id": chat, "type": kind}, "text": "Synthetic chat",
            **({"message_thread_id": thread} if thread is not None else {}),
        },
    }


def _accept(update, bindings, secret="synthetic_A"):
    return accept_telegram_update(
        update, bot_id=123, presented_secret=secret, configured_secret="synthetic_A", bindings=bindings,
    )


def test_private_message_identity_and_update_metadata(binding):
    sender = (1 << 44) + 123
    result = _accept(_message(sender=sender, chat=sender), {(sender, sender, None): binding})
    assert (result.kind, result.content, result.update_id, result.message_id) == ("text", "Synthetic chat", 99, 1)
    assert result.binding == binding
    assert result.chat_id == sender


@pytest.mark.parametrize("secret", [None, "incorrect", "synthetic_A\n", "ää"])
def test_bad_webhook_secret_denied_before_processing(secret):
    with pytest.raises(TelegramIngressDenied, match="authentication"):
        _accept(None, {}, secret)


@pytest.mark.parametrize("sender,chat,kind,thread", [
    (4, -11, "supergroup", 9), (3, -12, "supergroup", 9),
    (3, -11, "supergroup", 8), (3, -11, "supergroup", None),
    (3, -11, "channel", 9), (True, -11, "supergroup", 9),
])
def test_group_and_topic_never_fall_back_to_private_or_a_default_binding(binding, sender, chat, kind, thread):
    with pytest.raises(TelegramIngressDenied):
        _accept(_message(sender, chat, kind, thread), {(3, 3, None): binding, (3, -11, 9): binding})


def test_callbacks_require_the_clicking_sender_and_exact_topic(binding):
    message = _message(999, -11, "supergroup", 9)["message"]  # The bot sent the card.
    payload = {"update_id": 101, "callback_query": {
        "from": {"id": 3, "is_bot": False}, "id": "tg-marker", "message": message,
        "data": "untrusted-choice",
    }}
    link = {(3, -11, 9): binding}
    result = _accept(payload, link)
    assert (result.sender_id, result.kind, result.callback_id, result.content) == (3, "callback", "tg-marker", "untrusted-choice")
    assert result.binding == binding
    with pytest.raises(TelegramIngressDenied, match="Invalid Telegram message"):
        message["date"] = 0
        _accept(payload, link)
    with pytest.raises(TelegramIngressDenied, match="callback source"):
        payload["callback_query"]["inline_message_id"] = "inline"
        _accept(payload, link)


def test_unsupported_updates_and_attachments_are_distinct_from_admitted_text(binding):
    assert _accept({"update_id": 1, "edited_message": {}}, {}) is None
    bare = _message()
    del bare["message"]["text"]
    bare["message"]["document"] = {"file_id": "untrusted"}
    assert _accept(bare, {(3, 3, None): binding}) is None
    with pytest.raises(TelegramIngressDenied, match="not linked"):
        _accept(bare, {})


def test_callback_limit_is_utf8_bytes_and_forged_unicode_is_rejected(binding):
    payload = {"update_id": 101, "callback_query": {
        "from": {"id": 3, "is_bot": False}, "id": "id", "message": _message()["message"],
        "data": "🌺" * 16,
    }}
    links = {(3, 3, None): binding}
    assert _accept(payload, links).kind == "callback"
    payload["callback_query"]["data"] += "x"
    with pytest.raises(TelegramIngressDenied, match="callback data"):
        _accept(payload, links)
    payload["callback_query"]["data"] = chr(0xd800)
    with pytest.raises(TelegramIngressDenied, match="encoding"):
        _accept(payload, links)


def test_private_topics_cannot_fall_back_to_general_chat(binding):
    own_topic = TelegramBinding("alice", "topic-session")
    links = {(3, 3, None): binding, (3, 3, 9): own_topic}
    assert _accept(_message(thread=9), links).binding == own_topic
    with pytest.raises(TelegramIngressDenied, match="not linked"):
        _accept(_message(thread=10), links)
    with pytest.raises(TelegramIngressDenied, match="identity"):
        _accept(_message(sender=3, chat=9), links)


def test_only_small_native_text_documents_keep_a_sealed_reference(binding):
    from dataclasses import replace
    from src.telegram_ingress import TELEGRAM_TEXT_DOCUMENT_BYTES, require_telegram_inbound

    raw = _message()
    del raw["message"]["text"]
    raw["message"]["caption"] = "Read the attached note"
    descriptor = {"file_id": "opaque_file", "file_unique_id": "stable_ref", "file_size": 23,
                  "file_name": "example.md", "mime_type": "text/markdown"}
    raw["message"]["document"] = descriptor.copy()
    result = _accept(raw, {(3, 3, None): binding})
    assert result.kind == "document"
    assert result.content == "Read the attached note" and result.attachment.size == 23
    assert "opaque_file" not in repr(result)
    with pytest.raises(TelegramIngressDenied):
        require_telegram_inbound(replace(result, attachment=replace(result.attachment, size=19)))
    for change in (
        {"file_size": True}, {"file_size": TELEGRAM_TEXT_DOCUMENT_BYTES + 1},
        {"file_id": "../path"}, {"mime_type": "text/html"}, {"file_name": "too-dangerous.exe"},
    ):
        raw["message"]["document"] = descriptor | change
        assert _accept(raw, {(3, 3, None): binding}) is None


@pytest.mark.parametrize("content,command,offset", [
    ("/cancel", "/cancel", 0),
    ("/cancel", None, 0),
    ("/CANCEL@mnerys_bot \n", None, 0),
    ("/resume@mnerys_bot details", "/resume@mnerys_bot", 0),
    ("/start malformed-enrollment", None, 0),
    ("/start@mnerys_bot short", None, 0),
])
def test_bot_commands_without_a_native_handler_never_become_model_input(binding, content, command, offset):
    data = _message()
    data["message"]["text"] = content
    if command is not None:
        data["message"]["entities"] = [{"type": "bot_command", "offset": offset, "length": len(command)}]
    assert _accept(data, {(3, 3, None): binding}) is None


@pytest.mark.parametrize("content,entities", [
    ("/workspace/readme", []),
    ("Explain /cancel", [{"type": "bot_command", "offset": 8, "length": 7}]),
    ("/cancel was typed", [{"type": "bot_command", "offset": False, "length": 7}]),
])
def test_plain_paths_and_nonleading_commands_remain_regular_message_text(binding, content, entities):
    data = _message()
    data["message"].update(text=content, entities=entities)
    assert _accept(data, {(3, 3, None): binding}).content == content


def test_private_photo_selects_the_largest_eligible_variant_and_seals_it(binding):
    from dataclasses import replace
    from src.telegram_ingress import require_telegram_inbound

    raw = _message()
    message = raw["message"]
    message.pop("text")
    photo = {"file_id": "photo_ref", "file_unique_id": "photo_id", "width": 512, "height": 768}
    message["photo"] = [
        photo | {"file_id": "thumbnail", "file_unique_id": "thumb_id", "width": 120, "height": 160, "file_size": 2000},
        photo,
        photo | {"file_id": "above_limit", "width": 4096},
        photo | {"file_id": "too_large", "width": 1024, "file_size": 3 * 1024 * 1024},
    ]
    links = {(3, 3, None): binding}
    update = _accept(raw, links)
    assert update.kind == "photo"
    assert update.content == "Describe the attached image."
    assert update.attachment.file_id == "photo_ref" and update.attachment.size is None
    assert "photo_ref" not in repr(update)
    with pytest.raises(TelegramIngressDenied):
        require_telegram_inbound(replace(update, attachment=replace(update.attachment, width=768)))

    message["media_group_id"] = "fixture_album"
    assert _accept(raw, links) is None
    message.pop("media_group_id")
    message["document"] = {"file_id": "wrong-source"}
    with pytest.raises(TelegramIngressDenied, match="Ambiguous"):
        _accept(raw, links)
