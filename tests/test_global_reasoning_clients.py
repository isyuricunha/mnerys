"""Focused Gateway transport and Utility/Research propagation, no real HTTP or database."""
from pathlib import Path
import asyncio
import sys

import httpx
import pytest


@pytest.fixture
def cli_modules(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "packages/mnerys-cli"))
    from mnerys_cli.client import GatewayClient
    from mnerys_cli.async_client import AsyncGatewayClient
    return GatewayClient, AsyncGatewayClient


def test_cli_same_gateway_account_preferences(cli_modules):
    GatewayClient, _ = cli_modules
    seen=[]
    def send(req):
        seen.append((req.method,req.url.path,req.headers.get("Authorization","")))
        assert req.url.path == "/api/v1/reasoning"
        if req.method=="GET":
            return httpx.Response(200,json={"effort":"medium"})
        assert req.method=="PUT" and req.content==b'{"effort":"max"}'
        return httpx.Response(200,json={"effort":"max"})
    client=GatewayClient("https://gateway.example.com", "test-token",transport=httpx.MockTransport(send))
    try:
        assert client.reasoning()["effort"]=="medium"
        assert client.set_reasoning("max")["effort"]=="max"
    finally:
        client.close()
    assert [x[0] for x in seen]==["GET","PUT"]
    assert all(x[2]=="Bearer test-token" for x in seen)


def test_tui_async_client_same_gateway_account_preferences(cli_modules):
    _, AsyncGatewayClient = cli_modules
    seen=[]
    def send(req):
        seen.append((req.method,req.url.path))
        return httpx.Response(200,json={"effort":"high"})
    async def run():
        client=AsyncGatewayClient("https://gateway.example.com", "token", transport=httpx.MockTransport(send))
        try:
            assert (await client.reasoning())["effort"]=="high"
            assert (await client.set_reasoning("high"))["effort"]=="high"
        finally:
            await client.close()
    asyncio.run(run())
    assert seen==[("GET","/api/v1/reasoning"),("PUT","/api/v1/reasoning")]


def test_utility_role_resolves_account_policy(monkeypatch):
    import src.global_reasoning as gr
    import src.model_reasoning_levels as catalog
    import src.utility_effort as utility
    monkeypatch.setattr(gr,"global_preference",lambda owner=None:"max")
    monkeypatch.setattr(catalog,"supported_reasoning_levels",lambda model,url:["low","high"])
    monkeypatch.setattr(utility,"utility_routes",lambda owner=None: {("https://gateway.example.com/v1","model")})
    assert utility.effort_for_route("https://gateway.example.com/v1","model","owner")=="high"
    factory=utility.candidate_effort_factory("owner")
    assert factory is not None
    result=factory(0,"https://gateway.example.com/v1","model",{})
    assert result=={"kwargs":{"reasoning_effort":"high"}}


def test_research_engine_forwards_resolved_effort(monkeypatch):
    import src.llm_core as llm
    from src.deep_research import DeepResearcher
    observed={}
    async def fake_llm_call_async(**kwargs):
        observed.update(kwargs)
        return "research result"
    monkeypatch.setattr(llm,"llm_call_async",fake_llm_call_async)
    researcher=DeepResearcher(
        llm_endpoint="https://gateway.example.com/v1",
        llm_model="model",reasoning_effort="high",
    )
    assert asyncio.run(researcher._llm([{"role":"user","content":"test"}]))=="research result"
    assert observed["reasoning_effort"]=="high"
    assert observed["model"]=="model"
