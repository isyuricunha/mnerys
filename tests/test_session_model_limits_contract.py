"""Focused provider limits and shared Gateway contract; no real endpoints/DB."""
import asyncio
from types import SimpleNamespace

import pytest

from src import session_model_limits as limits


def fake_session(model="deepseek-v4-flash", endpoint="https://models.example.com/v1", override=None):
    return SimpleNamespace(
        model=model, endpoint_url=endpoint, endpoint_id="ep-private",
        max_tokens_override=override, revision=1,
    )


@pytest.mark.parametrize(("payload","expected"), [
    ({"data":[{"id":"model-a","context_length":262144,"max_output_tokens":16384}]},
     {"context_length":262144,"max_output_tokens":16384}),
    ({"data":[{"id":"model-a","max_input_tokens":1000000,"max_tokens":128000}]},
     {"context_length":1000000,"max_output_tokens":128000}),
    ({"models":[{"name":"model-a","meta":{"n_ctx":32768,"max_completion_tokens":4096}}]},
     {"context_length":32768,"max_output_tokens":4096}),
    ({"data":[{"id":"model-b","context_length":999999}]}, {}),
    ({"data":[{"id":"model-a","max_output_tokens":0,"context_length":-1}]}, {}),
    ({"data":[{"id":"model-a","context_length":"nan","max_tokens":True}]}, {}),
    ({"data":[{"id":"model-a","context_length":50000000,"max_tokens":60000000}]}, {}),
    ({}, {}),
])
def test_provider_report_is_strictly_model_specific(payload,expected):
    assert limits._extract_model_limits(payload,"model-a")==expected


def test_reported_values_win_over_deepseek_legacy_64k(monkeypatch):
    monkeypatch.setattr(limits,"_provider_limits_for_session",lambda *_: {
        "context_length":256000, "max_output_tokens":8192,
    })
    result=limits.limits_for_session(fake_session(override=32000),"owner-a")
    assert result["context_length"]==256000
    assert result["context_source"]=="provider"
    assert result["max_output_tokens"]==8192
    assert result["max_output_source"]=="provider"
    assert result["effective_output_tokens"]==8192


def test_unreported_output_is_unknown_not_unlimited(monkeypatch):
    monkeypatch.setattr(limits,"_provider_limits_for_session",lambda *_:{})
    result=limits.limits_for_session(fake_session(),"owner-a")
    assert result["max_output_tokens"] is None
    assert result["max_output_source"]=="unknown"
    assert result["max_tokens_override"] is None
    assert result["context_source"] in {"built_in","models_dev","unknown"}


def test_provider_reported_fields_are_per_session(monkeypatch):
    def report(sess,owner):
        assert owner=="owner-a"
        return {"context_length":65536,"max_output_tokens":4000} if sess.model=="model-a" else {
            "context_length":131072,"max_output_tokens":15000,
        }
    monkeypatch.setattr(limits,"_provider_limits_for_session",report)
    a=limits.limits_for_session(fake_session("model-a"),"owner-a")
    b=limits.limits_for_session(fake_session("model-b"),"owner-a")
    assert a["context_length"]==65536 and a["max_output_tokens"]==4000
    assert b["context_length"]==131072 and b["max_output_tokens"]==15000


@pytest.mark.parametrize(("requested","reported","expected"), [
    (9000,4096,4096),
    (9000,None,9000),
    (50000,None,32768),
    (131072,131072,131072),
    (200000,200000,131072),
    (4096,1024,1024),
])
def test_session_generation_setting_model_aware_clamp(requested,reported,expected):
    assert limits.clamp_output_override(requested,reported)==expected


def test_explicit_model_limits_clamp_runtime_allocation(monkeypatch):
    monkeypatch.setattr(limits,"_provider_limits_for_session",lambda *_:{"max_output_tokens":4096})
    assert limits.output_budget_for_session(fake_session(override=9000),"owner-a")==4096
    assert limits.output_budget_for_session(fake_session(),"owner-a")==0


def test_uncertain_model_maintains_bounded_legacy_manual_cap(monkeypatch):
    monkeypatch.setattr(limits,"_provider_limits_for_session",lambda *_:{})
    assert limits.output_budget_for_session(fake_session(model="not-on-registry",override=40000),"owner-a")==32768


def test_provider_probe_does_not_touch_unregistered_credential(monkeypatch):
    monkeypatch.setattr(limits,"_registered_endpoint",lambda *_:None)
    def forbidden(*_):
        raise AssertionError("Unregistered endpoint must not be contacted")
    monkeypatch.setattr(limits,"_fetch_provider_limits",forbidden)
    assert limits._provider_limits_for_session(fake_session(),"owner-a")=={}


def test_missing_optional_socks_support_does_not_fail_the_metadata_view(monkeypatch):
    import sys

    # No external request: HTTPX must stop at optional transport construction.
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                 "http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "socks5h://127.0.0.1:9")
    monkeypatch.setitem(sys.modules, "socksio", None)
    assert limits._fetch_provider_limits("https://fixture.invalid/v1", "", "fixture") == {}


def test_owner_bound_cache_isolated_and_reused(monkeypatch):
    limits._cache.clear()
    calls=[]
    monkeypatch.setattr(limits,"_registered_endpoint",lambda sess,owner:{
        "id":"ep1","base":"https://models.example.com/v1","key":"REDACTED",
    })
    def fetch(base,key,model):
        calls.append(model)
        return {"context_length":131072}
    monkeypatch.setattr(limits,"_fetch_provider_limits",fetch)
    sess=fake_session(model="model-a")
    assert limits._provider_limits_for_session(sess,"alice")["context_length"]==131072
    assert limits._provider_limits_for_session(sess,"alice")["context_length"]==131072
    assert limits._provider_limits_for_session(sess,"bob")["context_length"]==131072
    assert calls==["model-a","model-a"]
    limits._cache.clear()


def test_cache_refreshes_after_endpoint_url_change(monkeypatch):
    limits._cache.clear()
    current={"base":"https://first.example.com/v1"}
    calls=[]
    monkeypatch.setattr(limits,"_registered_endpoint",lambda sess,owner:{
        "id":"same-id", "base":current["base"], "key":"REDACTED",
    })
    def fetch(base,api_key,model):
        calls.append(base)
        return {"context_length":65536 if "first" in base else 131072}
    monkeypatch.setattr(limits,"_fetch_provider_limits",fetch)
    session=fake_session(model="model-a")
    assert limits._provider_limits_for_session(session,"alice")["context_length"]==65536
    current["base"]="https://second.example.com/v1"
    assert limits._provider_limits_for_session(session,"alice")["context_length"]==131072
    assert len(calls)==2
    limits._cache.clear()


def test_gateway_limits_scope_enforced(monkeypatch):
    from routes import gateway_api
    session=fake_session()
    called=[]
    def admit(request,session_id):
        if request.owner!="alice":raise gateway_api.HTTPException(404,"not found")
        return object(),session
    monkeypatch.setattr(gateway_api,"_admit",admit)
    monkeypatch.setattr(gateway_api,"_require_owner",lambda r:r.owner)
    monkeypatch.setattr("src.gateway_session_store.read_session_limits_route", lambda *args, **kwargs: session)
    monkeypatch.setattr(limits,"limits_for_session",lambda s,o: called.append(o) or {
        "context_length":102400,"max_output_tokens":32768,
        "context_source":"provider","max_output_source":"provider",
        "max_tokens_override":None,"effective_output_tokens":None,
    })
    from fastapi import Response
    response = Response()
    authorized=asyncio.run(gateway_api.session_model_limits("s1",SimpleNamespace(owner="alice"),response))
    assert response.headers["Cache-Control"] == "private, no-store"
    assert authorized["model"]=="deepseek-v4-flash"
    assert authorized["max_output_tokens"]==32768
    assert called==["alice"]
    with pytest.raises(gateway_api.HTTPException) as error:
        asyncio.run(gateway_api.session_model_limits("s1",SimpleNamespace(owner="bob"),Response()))
    assert error.value.status_code==404
    assert called==["alice"]


def test_gateway_labels_limits_with_the_durable_route_used_for_the_probe(tmp_path, monkeypatch):
    from fastapi import Response
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from core import database
    from routes import gateway_api

    engine = create_engine(f"sqlite:///{tmp_path / 'route-limits.sqlite'}")
    database.Session.__table__.create(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", factory)
    cached = SimpleNamespace(model="stale-name", endpoint_id="stale-cache", incarnation_id="ephemeral-a")
    monkeypatch.setattr(gateway_api, "_admit", lambda *_: (object(), cached))
    monkeypatch.setattr(gateway_api, "_require_owner", lambda _: "alice")
    try:
        with factory.begin() as db:
            db.add(database.Session(
                id="conversation", owner="alice", name="Limits check", model="same-model",
                endpoint_id="primary", endpoint_url="https://primary.invalid/v1",
                max_tokens_override=4000, revision=2, incarnation_id=cached.incarnation_id,
            ))

        def simulate_probe(snapshot, owner):
            assert owner == "alice"
            measured = snapshot.endpoint_id
            if measured == "primary":
                with factory.begin() as db:
                    row = db.get(database.Session, "conversation")
                    row.endpoint_id = "secondary"
                    row.endpoint_url = "https://secondary.invalid/v1"
                    row.revision = 3
                cached.endpoint_id = "secondary"  # Looks updated while the response is in flight.
            return {"context_length": 65536 if measured == "primary" else 131072}

        monkeypatch.setattr(limits, "limits_for_session", simulate_probe)
        first = asyncio.run(gateway_api.session_model_limits("conversation", object(), Response()))
        second = asyncio.run(gateway_api.session_model_limits("conversation", object(), Response()))
        assert first == {"session_id": "conversation", "model": "same-model",
                         "endpoint_id": "primary", "revision": 2, "context_length": 65536}
        assert second == {"session_id": "conversation", "model": "same-model",
                          "endpoint_id": "secondary", "revision": 3, "context_length": 131072}
        cached.incarnation_id = "wrong-epoch"
        with pytest.raises(gateway_api.HTTPException) as error:
            asyncio.run(gateway_api.session_model_limits("conversation", object(), Response()))
        assert error.value.status_code == 404
    finally:
        engine.dispose()


def test_web_and_cli_limits_use_same_gateway_projection(monkeypatch):
    import pathlib
    monkeypatch.syspath_prepend(str(pathlib.Path(__file__).resolve().parents[1]/"packages/mnerys-cli"))
    from mnerys_cli.client import GatewayClient
    from mnerys_cli.async_client import AsyncGatewayClient
    import httpx
    events=[]
    def reply(request):
        events.append((request.method, request.url.path))
        return httpx.Response(200,json={"session_id":"s1","model":"x","context_length":512000,"max_output_tokens":16000})
    transport=httpx.MockTransport(reply)
    with GatewayClient("https://gateway.example.com","test",transport=transport) as client:
        assert client.model_limits("s1")["context_length"]==512000
    async def read():
        async with AsyncGatewayClient("https://gateway.example.com","test",transport=transport) as client:
            return await client.model_limits("s1")
    assert asyncio.run(read())["max_output_tokens"]==16000
    assert events==[("GET","/api/v1/sessions/s1/limits")]*2


def test_web_context_refuses_mixed_route_during_metadata_probe(tmp_path, monkeypatch):
    from fastapi import HTTPException, Response
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from core import database
    from routes.history import history_routes
    from src.gateway_admission import Principal

    engine = create_engine(f"sqlite:///{tmp_path / 'context-route.db'}")
    database.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", factory)
    live = fake_session()
    live.incarnation_id = "epoch"
    live.history = []
    live.get_context_messages = lambda: []
    owner = "alice"
    with factory.begin() as db:
        db.add(database.Session(id="s1", owner=owner, incarnation_id=live.incarnation_id,
                                name="Fixture", model=live.model, endpoint_id="a",
                                endpoint_url=live.endpoint_url, revision=2))
    monkeypatch.setattr(history_routes, "_verify_session_owner",
                        lambda *args: SimpleNamespace(principal=Principal(owner, "browser")))
    monkeypatch.setattr(history_routes, "effective_user", lambda _: owner)
    checked_models = []

    def probe(route, actual_owner):
        model = route.model
        assert actual_owner == owner
        checked_models.append(model)
        if len(checked_models) == 1:
            with factory.begin() as db:
                row = db.get(database.Session, "s1")
                row.model, row.endpoint_id, row.revision = "other-model", "b", 3
            live.model, live.endpoint_id = "other-model", "b"
        return {
            "context_length": 2048 if len(checked_models) == 1 else 4096,
            "context_source": "provider", "max_output_tokens": None, "max_output_source": "unknown",
            "effective_output_tokens": None, "max_tokens_override": None,
        }

    monkeypatch.setattr(limits, "limits_for_session", probe)
    router = history_routes.setup_history_routes(SimpleNamespace(get_session=lambda _: live))
    endpoint = next(route.endpoint for route in router.routes if route.path == "/api/session/{session_id}/context")
    try:
        with pytest.raises(HTTPException) as stale:
            asyncio.run(endpoint(SimpleNamespace(), "s1", Response()))
        assert stale.value.status_code == 409
        exact = asyncio.run(endpoint(SimpleNamespace(), "s1", Response()))
        assert exact["session_id"] == "s1" and exact["model"] == "other-model"
        assert exact["endpoint_id"] == "b" and exact["revision"] == 3 and exact["context_length"] == 4096
        assert "endpoint_url" not in exact
    finally:
        engine.dispose()


@pytest.mark.parametrize("outage", ["network", 502, 503, 504])
@pytest.mark.parametrize("cached_catalog", [False, True])
def test_metadata_recovers_after_transient_provider_outage(monkeypatch, outage, cached_catalog):
    import httpx

    from src import model_metadata

    # Exercise the real per-field precedence using a deterministic offline
    # catalog witness. No registered override may mask that provenance.
    catalog = {"limit": {"context": 32768, "output": 2048}} if cached_catalog else None
    monkeypatch.setattr(model_metadata, "_cache", SimpleNamespace(lookup=lambda *_: catalog))
    monkeypatch.setattr(model_metadata, "model_overrides", lambda: SimpleNamespace(
        overrides_for=lambda *_: {},
    ))

    clock = [1000.0]
    monkeypatch.setattr(limits, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(limits, "_cache", {})
    monkeypatch.setattr(limits, "_registered_endpoint", lambda *_: {
        "id": "registered", "base": "https://fixture.invalid/v1", "key": "",
    })
    calls = []

    def response(request):
        assert request.method == "GET" and request.url.path == "/v1/models"
        calls.append(request.url.path)
        if len(calls) == 1:
            if outage == "network":
                raise httpx.ConnectTimeout("private test transport detail", request=request)
            return httpx.Response(outage)
        return httpx.Response(200, json={"data": [{
            "id": "fixture-only", "context_length": 262144, "max_output_tokens": 4096,
        }]})

    original_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: original_client(
        **kwargs, transport=httpx.MockTransport(response),
    ))
    session = fake_session("fixture-only", "https://fixture.invalid/v1")
    fallback = limits.limits_for_session(session, "alice")
    expected_source = "models_dev" if cached_catalog else "unknown"
    assert fallback["max_output_source"] == fallback["context_source"] == expected_source
    assert (fallback["context_length"], fallback["max_output_tokens"]) == (
        (32768, 2048) if cached_catalog else (None, None)
    )
    clock[0] += 29
    assert limits.limits_for_session(session, "alice") == fallback
    assert len(calls) == 1
    clock[0] += 1
    recovered = limits.limits_for_session(session, "alice")
    assert recovered["max_output_source"] == recovered["context_source"] == "provider"
    assert (recovered["context_length"], recovered["max_output_tokens"]) == (262144, 4096)
    clock[0] += 30
    assert limits.limits_for_session(session, "alice") == recovered
    assert len(calls) == 2


@pytest.mark.parametrize(("status", "headers"), [
    (401, {}), (403, {}), (429, {}), (503, {"Retry-After": "180"}), (200, {}),
])
def test_provider_denials_opted_backoff_and_no_metadata_do_not_retry_early(monkeypatch, status, headers):
    import httpx

    clock = [1000.0]
    monkeypatch.setattr(limits, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(limits, "_cache", {})
    monkeypatch.setattr(limits, "_registered_endpoint", lambda *_: {
        "id": "registered", "base": "https://fixture.invalid/v1", "key": "",
    })
    calls = []

    def response(request):
        calls.append(request.method)
        return httpx.Response(status, headers=headers, json={"data": [{"id": "fixture-only"}]})

    original_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: original_client(
        **kwargs, transport=httpx.MockTransport(response),
    ))
    session = fake_session("fixture-only", "https://fixture.invalid/v1")
    assert limits._provider_limits_for_session(session, "alice") == {}
    clock[0] += 31
    assert limits._provider_limits_for_session(session, "alice") == {}
    assert calls == ["GET"]


def test_late_transient_failure_never_replaces_a_fresh_provider_report(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    monkeypatch.setattr(limits, "_cache", {})
    monkeypatch.setattr(limits, "_registered_endpoint", lambda *_: {
        "id": "registered", "base": "https://fixture.invalid/v1", "key": "",
    })
    entered, release = Event(), Event()
    expected = {"context_length": 262144, "max_output_tokens": 4096}

    def reply(*_):
        if entered.is_set():
            return expected
        entered.set()
        assert release.wait(5)
        return None

    monkeypatch.setattr(limits, "_fetch_provider_limits", reply)
    session = fake_session("fixture-only", "https://fixture.invalid/v1")
    with ThreadPoolExecutor(max_workers=1) as executor:
        failed = executor.submit(limits._provider_limits_for_session, session, "alice")
        try:
            assert entered.wait(5)
            assert limits._provider_limits_for_session(session, "alice") == expected
        finally:
            release.set()
        assert failed.result(5) == expected
    assert limits._provider_limits_for_session(session, "alice") == expected
