"""Focused provider limits and shared Gateway contract; no real endpoints/DB."""
import asyncio
from types import SimpleNamespace

import pytest

from src import session_model_limits as limits


def fake_session(model="deepseek-v4-flash", endpoint="https://models.example.com/v1", override=None):
    return SimpleNamespace(
        model=model, endpoint_url=endpoint, endpoint_id="ep-private",
        max_tokens_override=override,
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
    monkeypatch.setattr(limits,"limits_for_session",lambda s,o: called.append(o) or {
        "context_length":102400,"max_output_tokens":32768,
        "context_source":"provider","max_output_source":"provider",
        "max_tokens_override":None,"effective_output_tokens":None,
    })
    authorized=asyncio.run(gateway_api.session_model_limits("s1",SimpleNamespace(owner="alice")))
    assert authorized["model"]=="deepseek-v4-flash"
    assert authorized["max_output_tokens"]==32768
    assert called==["alice"]
    with pytest.raises(gateway_api.HTTPException) as error:
        asyncio.run(gateway_api.session_model_limits("s1",SimpleNamespace(owner="bob")))
    assert error.value.status_code==404
    assert called==["alice"]


def test_web_and_cli_limits_use_same_gateway_projection(monkeypatch):
    import pathlib
    monkeypatch.syspath_prepend(str(pathlib.Path(__file__).resolve().parents[1]/"packages/mnerys-cli"))
    from mnerys_cli.client import GatewayClient
    from mnerys_cli.async_client import AsyncGatewayClient
    import httpx
    events=[]
    def reply(request):
        events.append((request.method, request.url.path))
        return httpx.Response(200,json={"model":"x","context_length":512000,"max_output_tokens":16000})
    transport=httpx.MockTransport(reply)
    with GatewayClient("https://gateway.example.com","test",transport=transport) as client:
        assert client.model_limits("s1")["context_length"]==512000
    async def read():
        async with AsyncGatewayClient("https://gateway.example.com","test",transport=transport) as client:
            return await client.model_limits("s1")
    assert asyncio.run(read())["max_output_tokens"]==16000
    assert events==[("GET","/api/v1/sessions/s1/limits")]*2
