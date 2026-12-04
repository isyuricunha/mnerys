"""Native Bot API request/receipt checks without live credentials or traffic."""
import json
from types import SimpleNamespace

import pytest

from src.telegram_bot_api import (
    TelegramBotApi, TelegramDeliveryRejected, TelegramDeliveryUnknown, TelegramMessageReceipt, TelegramRateLimited,
)


TOKEN = "42:fake-token-for-tests"
CHAT = 829


def _body(payload, *, status=200):
    return status, json.dumps(payload).encode()


def _message(chat=CHAT, message=7, thread=None):
    return _body({"ok": True, "result": {
        "chat": {"id": chat}, "message_id": message, **({"message_thread_id": thread} if thread is not None else {}),
    }})


def test_send_and_edit_verify_exact_receipts_plain_text_and_scoped_reply():
    calls = []

    def post(path, payload):
        calls.append((path, json.loads(payload)))
        if path.endswith("/getMe"):
            return _body({"ok": True, "result": {"id": 42, "is_bot": True, "username": "fixture_bot"}})
        return _message(thread=2)

    api = TelegramBotApi(TOKEN, transport=post)
    assert api.verify_identity() == "fixture_bot"
    receipt = api.send_text(CHAT, "<b>literal</b>", thread_id=2, reply_to=88)
    assert receipt == TelegramMessageReceipt(42, CHAT, 7, 2)
    assert api.edit_text(receipt, "Final text") == receipt
    assert calls[0] == (f"/bot{TOKEN}/getMe", {})
    assert calls[1] == (f"/bot{TOKEN}/sendMessage", {
        "chat_id": CHAT, "text": "<b>literal</b>", "message_thread_id": 2,
        "link_preview_options": {"is_disabled": True}, "reply_parameters": {"message_id": 88},
    })
    assert calls[2] == (f"/bot{TOKEN}/editMessageText", {
        "chat_id": CHAT, "message_id": 7, "text": "Final text",
        "link_preview_options": {"is_disabled": True},
    })


def test_only_confirmed_rate_limit_is_retryable_and_no_requests_automatically_repeat():
    calls = []

    def response(path, body):
        calls.append(path)
        return _body({"ok": False, "error_code": 429, "description": "private details",
                      "parameters": {"retry_after": 17}}, status=429)

    api = TelegramBotApi(TOKEN, transport=response)
    with pytest.raises(TelegramRateLimited) as error:
        api.send_text(CHAT, "Unshared text")
    assert error.value.retry_after == 17 and len(calls) == 1
    assert "private details" not in str(error.value)


@pytest.mark.parametrize("response", [
    _message(chat=1), _message(thread=2), _message(message=False),
    (200, b"wrong response"), (200, b"X" * (256 * 1024 + 1)),
    (307, b"redirect"), (503, b"proxy error"),
])
def test_uncertain_response_is_not_confirmation(response):
    api = TelegramBotApi(TOKEN, transport=lambda *_: response)
    with pytest.raises(TelegramDeliveryUnknown):
        api.send_text(CHAT, "Result")


def test_raw_error_and_token_are_never_echoed():
    def fail(path, _):
        raise OSError(path)

    with pytest.raises(TelegramDeliveryUnknown) as error:
        TelegramBotApi(TOKEN, transport=fail).send_text(CHAT, "Sensitive message")
    assert TOKEN not in str(error.value)
    assert "Sensitive message" not in str(error.value)
    assert error.value.__suppress_context__


def test_envelope_denial_and_cross_bot_edit_dont_counts_as_success():
    api = TelegramBotApi(TOKEN, transport=lambda *_: _body({"ok": False, "error_code": 403}, status=403))
    with pytest.raises(TelegramDeliveryRejected):
        api.send_text(CHAT, "Denied")
    with pytest.raises(ValueError, match="receipt"):
        api.edit_text(TelegramMessageReceipt(18, CHAT, 7), "Wrong sender")


@pytest.mark.parametrize("response", [
    _body({"ok": False, "error_code": 403.0}, status=403),
    _body({"ok": False, "error_code": "403"}, status=403),
    _body({"ok": False, "error_code": 401}, status=403),
    _body({"ok": False, "error_code": 429.0, "parameters": {"retry_after": 17}}, status=429),
    _body({"ok": True, "result": {"chat": {"id": CHAT}, "message_id": 7}}, status=200.0),
])
def test_malformed_status_and_error_code_preserve_delivery_uncertainty(response):
    calls = []

    def post(path, _):
        calls.append(path.rsplit("/", 1)[-1])
        return response

    api = TelegramBotApi(TOKEN, transport=post)
    with pytest.raises(TelegramDeliveryUnknown):
        api.send_text(CHAT, "Result")
    assert calls == ["sendMessage"]


@pytest.mark.parametrize(("webhook", "exception"), [
    ("https://webhook.example.invalid/private-path", TelegramDeliveryRejected),
    (None, TelegramDeliveryUnknown),
    ("", None),
])
def test_polling_preflight_checks_mode_without_changing_or_exposing_webhook(webhook, exception):
    calls = []

    def post(path, body):
        calls.append((path.rsplit("/", 1)[-1], json.loads(body)))
        return _body({"ok": True, "result": {"url": webhook, "last_error_message": "private details"}})

    api = TelegramBotApi(TOKEN, transport=post)
    if exception is None:
        api.verify_polling_available()
    else:
        with pytest.raises(exception) as error:
            api.verify_polling_available()
        assert TOKEN not in str(error.value)
        assert "private-path" not in str(error.value)
        assert "private details" not in str(error.value)
        if isinstance(error.value, TelegramDeliveryRejected):
            assert error.value.status_code == 409
    assert calls == [("getWebhookInfo", {})]


def test_bounds_are_checked_before_transport():
    def unexpected(*_):
        pytest.fail("invalid user input reached the Telegram network adapter")

    api = TelegramBotApi(TOKEN, transport=unexpected)
    for text in ("", "🌜" * 2049, chr(0xD800)):
        with pytest.raises(ValueError):
            api.send_text(CHAT, text)
    with pytest.raises(ValueError):
        api.send_text(True, "Message")
    with pytest.raises(ValueError):
        TelegramBotApi("42:fake/rewritten-path", transport=unexpected)


def test_native_https_client_uses_fixed_origin_no_redirects_and_closes(monkeypatch):
    trace = []

    class Reply:
        status = 200

        def getheader(self, _header, default):
            return default

        def read1(self, limit):
            trace.append(("read", limit))
            return self.data.pop(0)

        data = [_message()[1], b""]

    def open_connection(host, *, timeout):
        trace.append(("host", host, timeout))
        return SimpleNamespace(
            request=lambda method, path, body, headers: trace.append(("request", method, path, headers)),
            getresponse=Reply,
            close=lambda: trace.append(("close",)),
        )

    monkeypatch.setattr("src.telegram_bot_api.HTTPSConnection", open_connection)
    assert TelegramBotApi(TOKEN).send_text(CHAT, "Synthetic").message_id == 7
    assert trace[0] == ("host", "api.telegram.org", 8)
    assert trace[1][1:3] == ("POST", f"/bot{TOKEN}/sendMessage")
    assert trace[-1] == ("close",)


def _raw_update(update_id=12, text="Fixture text"):
    return {"update_id": update_id, "message": {
        "message_id": 36, "date": 1000,
        "from": {"id": CHAT, "is_bot": False}, "chat": {"id": CHAT, "type": "private"}, "text": text,
    }}


def test_native_long_poll_feeds_shared_ingress_without_a_fake_webhook_secret():
    from dataclasses import replace

    from src.telegram_ingress import (
        TelegramBinding, TelegramIngressDenied, TelegramPolledUpdate, accept_polled_update, read_polled_pairing_claim,
    )

    requests = []

    def post(path, body):
        requests.append((path, json.loads(body)))
        return _body({"ok": True, "result": [_raw_update(), _raw_update(13, "/start " + "A" * 43)]})

    api = TelegramBotApi(TOKEN, transport=post)
    updates = api.get_updates(next_offset=11, limit=2, wait_seconds=12)
    assert requests == [(f"/bot{TOKEN}/getUpdates", {
        "offset": 11, "limit": 2, "timeout": 12, "allowed_updates": ["message", "callback_query"],
    })]
    destination = TelegramBinding("alice", "one")
    assert accept_polled_update(updates[0], bindings={(CHAT, CHAT, None): destination}).binding == destination
    assert "Fixture text" not in repr(updates[0])
    assert read_polled_pairing_claim(updates[0]) is None
    assert read_polled_pairing_claim(updates[1]).sender_id == CHAT
    for forged in (replace(updates[0], bot_id=99), TelegramPolledUpdate(42, 12, b"{}")):
        with pytest.raises(TelegramIngressDenied, match="verified"):
            accept_polled_update(forged, bindings={})


@pytest.mark.parametrize("updates", [[_raw_update(10)], [_raw_update(11), _raw_update(11)], [{"update_id": True}]])
def test_out_of_order_and_malformed_polling_responses_are_unconfirmed(updates):
    api = TelegramBotApi(TOKEN, transport=lambda *_: _body({"ok": True, "result": updates}))
    with pytest.raises(TelegramDeliveryUnknown):
        api.get_updates(next_offset=11)


def test_empty_poll_without_cursor_does_not_send_an_offset():
    def poll(path, payload):
        assert path.endswith("/getUpdates") and "offset" not in json.loads(payload)
        return _body({"ok": True, "result": []})

    assert TelegramBotApi(TOKEN, transport=poll).get_updates(next_offset=None) == ()


@pytest.mark.parametrize("file_path", ["documents/file_1.txt", "another/nested/path.txt", "plain.txt"])
def test_bounded_telegram_file_download_uses_only_the_fixed_native_path(file_path):
    from src.telegram_ingress import TelegramTextDocument

    content = "Small synthetic attachment 🐈".encode("utf-8")
    seen = []

    def info(path, body):
        assert path == f"/bot{TOKEN}/getFile" and json.loads(body) == {"file_id": "opaque"}
        return _body({"ok": True, "result": {"file_unique_id": "same", "file_size": len(content),
                                            "file_path": file_path}})

    def download(path, limit):
        seen.append((path, limit))
        return 200, content

    api = TelegramBotApi(TOKEN, transport=info, download_transport=download)
    assert api.fetch_text_document(TelegramTextDocument("opaque", "same", len(content), ".txt")) == content
    assert seen == [(f"/file/bot{TOKEN}/{file_path}", len(content))]


@pytest.mark.parametrize("change", [
    {"file_path": "https://outside.invalid/file"},
    {"file_path": "documents/../token"},
    {"file_path": "documents/%2fhidden"},
    {"file_path": "documents/file?auth=1"},
    {"file_unique_id": "other"},
    {"file_size": 90},
])
def test_telegram_file_mismatch_never_reaches_the_download_stage(change):
    from src.telegram_bot_api import TelegramDocumentRejected
    from src.telegram_ingress import TelegramTextDocument

    metadata = {"file_path": "documents/file_1.txt", "file_unique_id": "same", "file_size": 4} | change
    api = TelegramBotApi(
        TOKEN, transport=lambda *_: _body({"ok": True, "result": metadata}),
        download_transport=lambda *_: pytest.fail("Unsafe file metadata reached download"),
    )
    with pytest.raises(TelegramDocumentRejected):
        api.fetch_text_document(TelegramTextDocument("opaque", "same", 4, ".txt"))


@pytest.mark.parametrize("content", [b"\x00abc", b"\xffabc", b"    ", b"too long"])
def test_telegram_file_bytes_are_not_trusted_from_a_mime_label(content):
    from src.telegram_bot_api import TelegramDocumentRejected
    from src.telegram_ingress import TelegramTextDocument

    api = TelegramBotApi(
        TOKEN, transport=lambda *_: _body({"ok": True, "result": {
            "file_path": "documents/file_1.txt", "file_unique_id": "same", "file_size": 4,
        }}),
        download_transport=lambda *_: (200, content),
    )
    with pytest.raises(TelegramDocumentRejected):
        api.fetch_text_document(TelegramTextDocument("opaque", "same", 4, ".txt"))


def test_native_download_caps_success_and_closes_the_connection(monkeypatch):
    from src import telegram_bot_api as bot

    class Reply:
        status = 200

        def getheader(self, _name, default):
            return default

        def read1(self, size):
            assert size == 5
            return b"x" * size

    class Connection:
        closed = False

        def request(self, method, path, body, _headers):
            assert (method, path, body) == ("GET", f"/file/bot{TOKEN}/fixture.txt", None)

        def getresponse(self):
            return Reply()

        def close(self):
            self.closed = True

    connection = Connection()

    def connect(host, **_kwargs):
        assert host == "api.telegram.org"
        return connection

    monkeypatch.setattr(bot, "HTTPSConnection", connect)
    with pytest.raises(bot.TelegramDocumentRejected):
        bot._download_https(f"/file/bot{TOKEN}/fixture.txt", 4)
    assert connection.closed


@pytest.mark.parametrize("returned_size", [None, 123, 2 * 1024 * 1024 + 1, True])
def test_photo_get_file_bounds_unknown_size_and_rejects_conflicting_size(returned_size):
    from src.telegram_bot_api import TelegramDocumentRejected
    from src.telegram_ingress import TelegramPhoto

    data = {"file_path": "photos/variant", "file_unique_id": "stable_photo"}
    if returned_size is not None:
        data["file_size"] = returned_size
    seen = []
    content = b"x" * 123

    def download(path, limit):
        assert path.endswith("/photos/variant")
        seen.append(limit)
        return 200, content

    api = TelegramBotApi(TOKEN, transport=lambda *_: _body({"ok": True, "result": data}), download_transport=download)
    photo = TelegramPhoto("opaque", "stable_photo", None, 12, 16)
    if returned_size in (None, 123):
        assert api.fetch_photo(photo) == content
        assert seen == [returned_size or 2 * 1024 * 1024]
    else:
        with pytest.raises(TelegramDocumentRejected):
            api.fetch_photo(photo)
        assert not seen
