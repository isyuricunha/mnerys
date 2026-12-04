"""Opt-in Bot API lifecycle and same-origin owner enrollment, no real bot."""
import asyncio
import json
from threading import Event
from time import monotonic
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import Base, Session, TelegramEnrollment, TelegramSessionLink
from routes import gateway_api
from src.gateway_admission import Principal
from src.telegram_bot_api import TelegramBotApi
from src.telegram_ingress import read_telegram_pairing_claim
from src.telegram_runtime import TelegramRuntime, configured_telegram_runtime


BOT = 42
TOKEN = "42:synthetic-staging-token"
ORIGIN = "http://testserver"
BROWSER = {"Origin": ORIGIN, "Sec-Fetch-Site": "same-origin"}


@pytest.fixture
def database(tmp_path):
    engine = create_engine("sqlite:///" + str(tmp_path / "runtime.sqlite"))
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    with factory.begin() as db:
        db.add(Session(id="chat", name="Chat", endpoint_url="http://example.invalid", model="stub",
                       owner="alice", incarnation_id="test-epoch"))
    try:
        yield factory
    finally:
        engine.dispose()


def _reply(obj):
    return 200, json.dumps({"ok": True, "result": obj}).encode()


def test_connector_does_not_read_config_or_make_requests_without_explicit_enablement():
    def unexpected(_):
        pytest.fail("Bot factory invoked while disabled")

    dependencies = dict(services=None, sessions=lambda: None, load_session=lambda _: None,
                        authenticated=False, bot_factory=unexpected)
    assert configured_telegram_runtime({"MNERYS_TELEGRAM_BOT_TOKEN": TOKEN}, **dependencies) is None
    with pytest.raises(ValueError, match="browser authentication"):
        configured_telegram_runtime({"MNERYS_TELEGRAM_ENABLED": "1"}, **dependencies)
    with pytest.raises(ValueError, match="single Gateway"):
        configured_telegram_runtime({"MNERYS_TELEGRAM_ENABLED": "1", "WEB_CONCURRENCY": "2"},
                                    **(dependencies | {"authenticated": True}))


@pytest.mark.asyncio
async def test_runtime_refuses_existing_webhook_without_changing_it_or_polling(database):
    calls = []

    def post(path, body):
        method = path.rsplit("/", 1)[-1]
        calls.append(method)
        if method == "getMe":
            return _reply({"id": BOT, "is_bot": True, "username": "mnerys_fixture_bot"})
        if method == "getWebhookInfo":
            return _reply({"url": "https://unrelated.example.invalid/private-webhook"})
        pytest.fail("An existing webhook must not be removed or used")

    api = TelegramBotApi(TOKEN, transport=post)
    runtime = TelegramRuntime(SimpleNamespace(gateway_turn_records=object()), database, lambda _: None, api)
    await runtime.run()
    assert runtime.username is None and calls == ["getMe", "getWebhookInfo"]
    await runtime.run()
    assert runtime.username is None and calls == ["getMe", "getWebhookInfo"] * 2


@pytest.mark.asyncio
async def test_runtime_becomes_ready_after_identity_check_and_cancels_cleanly(database):
    calls = []

    def post(path, body):
        method = path.rsplit("/", 1)[-1]
        calls.append(method)
        if method == "getMe":
            return _reply({"id": BOT, "is_bot": True, "username": "mnerys_fixture_bot"})
        if method == "getWebhookInfo":
            return _reply({"url": ""})
        if method == "getUpdates":
            return _reply([])
        pytest.fail("No sends without a verified target")

    api = TelegramBotApi(TOKEN, transport=post)
    runtime = TelegramRuntime(SimpleNamespace(gateway_turn_records=object()), database, lambda _: None, api)
    task = asyncio.create_task(runtime.run())
    try:
        for _ in range(100):
            if "getUpdates" in calls:
                break
            await asyncio.sleep(0.01)
        assert runtime.username == "mnerys_fixture_bot"
        assert calls[:3] == ["getMe", "getWebhookInfo", "getUpdates"]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert runtime.username is None


@pytest.mark.asyncio
@pytest.mark.parametrize("miss", ("transport", "rate-limit"))
async def test_runtime_rechecks_startup_after_a_temporary_bot_api_failure(database, miss):
    loop = asyncio.get_running_loop()
    first_miss = asyncio.Event()
    polling = asyncio.Event()
    calls, request_times = [], []

    def post(path, body):
        method = path.rsplit("/", 1)[-1]
        calls.append(method)
        request_times.append(monotonic())
        if method == "getMe":
            if miss == "transport" and calls.count(method) == 1:
                loop.call_soon_threadsafe(first_miss.set)
                raise OSError("synthetic connection interruption")
            return _reply({"id": BOT, "is_bot": True, "username": "mnerys_fixture_bot"})
        if method == "getWebhookInfo":
            if miss == "rate-limit" and calls.count(method) == 1:
                loop.call_soon_threadsafe(first_miss.set)
                return 429, json.dumps({
                    "ok": False, "error_code": 429, "parameters": {"retry_after": 1},
                }).encode()
            return _reply({"url": ""})
        if method == "getUpdates":
            loop.call_soon_threadsafe(polling.set)
            return _reply([])
        pytest.fail("Readiness must not send anything")

    api = TelegramBotApi(TOKEN, transport=post)
    runtime = TelegramRuntime(SimpleNamespace(gateway_turn_records=object()), database, lambda _: None, api)
    task = asyncio.create_task(runtime.run())
    try:
        await asyncio.wait_for(first_miss.wait(), timeout=5)
        assert runtime.username is None
        assert "getUpdates" not in calls
        await asyncio.wait_for(polling.wait(), timeout=3)
        assert runtime.username == "mnerys_fixture_bot"
        expected = ["getMe"] if miss == "transport" else ["getMe", "getWebhookInfo"]
        assert calls == [*expected, "getMe", "getWebhookInfo", "getUpdates"]
        assert request_times[len(expected)] - request_times[len(expected) - 1] >= 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert runtime.username is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ("unauthorized", "wrong-identity", "long-rate-limit"))
async def test_runtime_does_not_retry_definitive_or_over_budget_startup_failures(database, failure):
    calls = []

    def post(path, body):
        method = path.rsplit("/", 1)[-1]
        calls.append(method)
        assert method == "getMe"
        if failure == "unauthorized":
            return 401, b'{"ok":false,"error_code":401}'
        if failure == "wrong-identity":
            return _reply({"id": BOT + 1, "is_bot": True, "username": "mnerys_fixture_bot"})
        return 429, b'{"ok":false,"error_code":429,"parameters":{"retry_after":60}}'

    api = TelegramBotApi(TOKEN, transport=post)
    runtime = TelegramRuntime(SimpleNamespace(gateway_turn_records=object()), database, lambda _: None, api)
    await asyncio.wait_for(runtime.run(), timeout=2)
    assert runtime.username is None and calls == ["getMe"]


@pytest.mark.asyncio
async def test_runtime_bounds_unconfirmed_startup_verification(database, monkeypatch):
    calls, delays = [], []

    class ObservedAsyncio:
        def __getattr__(self, name):
            return getattr(asyncio, name)

        async def sleep(self, delay):
            delays.append(delay)

    monkeypatch.setattr("src.telegram_runtime.asyncio", ObservedAsyncio())

    def post(path, body):
        calls.append(path.rsplit("/", 1)[-1])
        return 503, b'{"ok":false,"error_code":503}'

    api = TelegramBotApi(TOKEN, transport=post)
    runtime = TelegramRuntime(SimpleNamespace(gateway_turn_records=object()), database, lambda _: None, api)
    await asyncio.wait_for(runtime.run(), timeout=2)
    assert runtime.username is None and calls == ["getMe"] * 3
    assert delays == [1, 2]


@pytest.mark.asyncio
async def test_runtime_cancel_during_startup_backoff_releases_guard(database, monkeypatch):
    loop = asyncio.get_running_loop()
    backoff, polling = asyncio.Event(), asyncio.Event()
    calls = []

    class ObservedAsyncio:
        def __getattr__(self, name):
            return getattr(asyncio, name)

        async def sleep(self, delay):
            backoff.set()
            await asyncio.sleep(delay)

    monkeypatch.setattr("src.telegram_runtime.asyncio", ObservedAsyncio())

    def post(path, body):
        method = path.rsplit("/", 1)[-1]
        calls.append(method)
        if method == "getMe":
            if len(calls) == 1:
                raise OSError("synthetic connection interruption")
            return _reply({"id": BOT, "is_bot": True, "username": "mnerys_fixture_bot"})
        if method == "getWebhookInfo":
            return _reply({"url": ""})
        if method == "getUpdates":
            loop.call_soon_threadsafe(polling.set)
            return _reply([])
        pytest.fail("Readiness must not send anything")

    api = TelegramBotApi(TOKEN, transport=post)
    runtime = TelegramRuntime(SimpleNamespace(gateway_turn_records=object()), database, lambda _: None, api)
    first = asyncio.create_task(runtime.run())
    try:
        await asyncio.wait_for(backoff.wait(), timeout=5)
        assert runtime.username is None
        with pytest.raises(RuntimeError, match="already active"):
            await runtime.run()
    finally:
        first.cancel()
        await asyncio.wait_for(asyncio.gather(first, return_exceptions=True), timeout=2)
    assert calls == ["getMe"]
    restarted = asyncio.create_task(runtime.run())
    try:
        await asyncio.wait_for(polling.wait(), timeout=5)
        assert calls == ["getMe", "getMe", "getWebhookInfo", "getUpdates"]
    finally:
        restarted.cancel()
        await asyncio.gather(restarted, return_exceptions=True)


@pytest.mark.asyncio
async def test_runtime_blocks_duplicate_start_during_identity_check_and_can_restart(database):
    initial_identity = asyncio.Event()
    polling = asyncio.Event()
    release_identity = Event()
    loop = asyncio.get_running_loop()
    calls = []

    def post(path, body):
        method = path.rsplit("/", 1)[-1]
        calls.append(method)
        if method == "getMe":
            if calls.count("getMe") == 1:
                loop.call_soon_threadsafe(initial_identity.set)
                assert release_identity.wait(timeout=5)
            return _reply({"id": BOT, "is_bot": True, "username": "mnerys_fixture_bot"})
        if method == "getWebhookInfo":
            return _reply({"url": ""})
        if method == "getUpdates":
            loop.call_soon_threadsafe(polling.set)
            return _reply([])
        pytest.fail("No sends without a verified target")

    api = TelegramBotApi(TOKEN, transport=post)
    runtime = TelegramRuntime(SimpleNamespace(gateway_turn_records=object()), database, lambda _: None, api)
    running = asyncio.create_task(runtime.run())
    try:
        await asyncio.wait_for(initial_identity.wait(), 5)
        assert runtime.username is None
        with pytest.raises(RuntimeError, match="already active"):
            await asyncio.wait_for(runtime.run(), timeout=1)
        assert calls == ["getMe"] and runtime.username is None
        release_identity.set()
        await asyncio.wait_for(polling.wait(), 5)
        assert runtime.username == "mnerys_fixture_bot"
    finally:
        release_identity.set()
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    assert runtime.username is None

    polling.clear()
    restarted = asyncio.create_task(runtime.run())
    try:
        await asyncio.wait_for(polling.wait(), 5)
        assert runtime.username == "mnerys_fixture_bot"
        assert calls.count("getMe") == calls.count("getWebhookInfo") == 2
    finally:
        restarted.cancel()
        await asyncio.gather(restarted, return_exceptions=True)
    assert runtime.username is None


def test_enrollment_http_roundtrip_is_browser_owned_same_origin_and_no_store(database, monkeypatch):
    app = FastAPI()
    app.include_router(gateway_api.router)
    app.state.session_manager = SimpleNamespace(
        get_session=lambda _: SimpleNamespace(id="chat", owner="alice", incarnation_id="test-epoch"),
    )
    app.state.gateway_turn_records = object()
    api = TelegramBotApi(TOKEN, transport=lambda *_: pytest.fail("HTTP enrollment never calls Telegram"))
    runtime = TelegramRuntime(app.state, database, app.state.session_manager.get_session, api)

    def identity(request):
        actor = request.headers.get("x-fixture-actor", "alice")
        if actor == "bearer":
            return Principal("alice", "bearer", frozenset({"chat"}))
        return Principal(actor, "browser")

    monkeypatch.setattr(gateway_api, "principal_for_chat_request", identity)
    app.state.telegram_runtime = runtime
    pairing = "/api/v1/telegram/pairing"
    with TestClient(app) as client:
        assert client.post(pairing + "/start", headers=BROWSER, json={"session_id": "chat"}).status_code == 503
        runtime.username = "mnerys_fixture_bot"  # Verified by the separate lifecycle test.
        assert client.post(pairing + "/start", headers=BROWSER | {"x-fixture-actor": "bearer"},
                           json={"session_id": "chat"}).status_code == 403
        assert client.post(pairing + "/start", headers={"Origin": "http://outside.invalid"},
                           json={"session_id": "chat"}).status_code == 403
        assert client.post(pairing + "/start", headers=BROWSER | {"x-fixture-actor": "bob"},
                           json={"session_id": "chat"}).status_code == 404
        offer = client.post(pairing + "/start", headers=BROWSER, json={"session_id": "chat"})
        assert offer.status_code == 201 and offer.headers["cache-control"] == "no-store"
        assert offer.headers["referrer-policy"] == "no-referrer"
        url = offer.json()["start_url"]
        assert url.startswith("https://t.me/mnerys_fixture_bot?start=")
        code = url.split("start=")[1]
        update = {"update_id": 29, "message": {
            "message_id": 5, "date": 10, "text": "/start " + code, "chat": {"id": 7, "type": "private"},
            "from": {"id": 7, "is_bot": False},
        }}
        claim = read_telegram_pairing_claim(
            update, bot_id=BOT, presented_secret="synthetic", configured_secret="synthetic",
        )
        verifier = runtime.enrollment.claim(claim).verification_code
        body = {"session_id": "chat", "pairing_id": offer.json()["pairing_id"], "verification_code": verifier}
        assert client.post(pairing + "/confirm", headers=BROWSER, json=body).json()["linked"] is True
        assert client.post(pairing + "/confirm", headers=BROWSER, json=body).status_code == 409
        links = client.get("/api/v1/telegram/links", params={"session_id": "chat"})
        assert links.headers["cache-control"] == "no-store"
        link, = links.json()["links"]
        assert link["chat_id"] == 7 and link["active"]
        revoke = {"session_id": "chat", "linked_session_id": link["session_id"], "chat_id": link["chat_id"],
                  "incarnation_id": link["incarnation_id"], "link_id": link["link_id"]}
        assert client.post("/api/v1/telegram/link/revoke", headers=BROWSER, json=revoke).json() == {"revoked": True}
        assert not client.get("/api/v1/telegram/links", params={"session_id": "chat"}).json()["links"]
    with database() as db:
        assert db.query(TelegramEnrollment).count() == db.query(TelegramSessionLink).count() == 0
