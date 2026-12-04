"""Focused parity tests: one owner preference shared by Chat/Utility/Research/CLI.

This suite uses only fake providers and in-memory preferences, never real DB or APIs.
"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from src import global_reasoning as reasoning


@pytest.mark.parametrize(("setting","expected"), (
    ("", "auto"), ("default", "auto"), ("auto","auto"), ("none","off"),
    ("off","off"), ("low","low"), ("medium","medium"), ("high","high"),
    ("max","max"), ("xhigh","max"), ("ultra","max"),
))
def test_normalization_and_legacy_config(setting, expected):
    assert reasoning.normalize_preference(setting)==expected


def test_invalid_choice_rejected():
    with pytest.raises(ValueError):
        reasoning.normalize_preference("ALL")


@pytest.mark.parametrize(("account","explicit","levels","expected"), (
    ("max",None,["low","medium","high"],"high"),
    ("max",None,["low","medium","high","xhigh"],"xhigh"),
    ("high",None,["low","medium","high"],"high"),
    ("medium",None,["low","high"],None),
    ("off",None,["none","low","high"],"none"),
    ("off",None,["low","high"],None),
    ("auto",None,["low","high"],None),
    ("auto","low",["low","high"],"low"),
    ("high","low",["low","high"],"high"),
    ("auto","xhigh",["xhigh","high"],"xhigh"),
    ("auto","99999",["low","high"],None),
))
def test_preference_mapping_owner_global_wins(monkeypatch,account,explicit,levels,expected):
    import src.model_reasoning_levels as catalog
    monkeypatch.setattr(catalog,"supported_reasoning_levels",lambda *_: list(levels))
    monkeypatch.setattr(reasoning,"global_preference",lambda _owner=None: account)
    assert reasoning.effective_effort(
        "some-model","https://gateway.example.com/v1",
        owner="alice",explicit=explicit
    )==expected


def test_deepseek_medium_maps_to_documented_high(monkeypatch):
    import src.model_reasoning_levels as catalog
    monkeypatch.setattr(catalog,"supported_reasoning_levels",lambda *_: ["none","low","high","max"])
    monkeypatch.setattr(reasoning,"global_preference",lambda _owner=None: "medium")
    assert reasoning.effective_effort("deepseek-v4-flash","https://gateway.example.com/v1",owner="alice")=="high"


def test_unknown_provider_does_not_get_fabricated_effort(monkeypatch):
    import src.model_reasoning_levels as catalog
    monkeypatch.setattr(catalog,"supported_reasoning_levels",lambda *_: [])
    monkeypatch.setattr(reasoning,"global_preference",lambda _owner=None: "max")
    assert reasoning.effective_preference_label(
        "unlisted-model","https://gateway.example.com/v1",owner="alice"
    )=={"requested":"max","applied":None,"status":"unsupported"}


def test_gateway_account_read_write_owner_isolated(tmp_path, monkeypatch):
    from routes import gateway_api
    import routes.prefs_routes as prefs
    monkeypatch.setattr(prefs, "PREFS_FILE", str(tmp_path / "preferences.json"))
    monkeypatch.setattr(gateway_api,"_require_owner",lambda request:request.owner)
    prefs.set_user_preference("bob", "default_reasoning_effort", "low")
    alice=SimpleNamespace(owner="alice")
    bob=SimpleNamespace(owner="bob")
    from routes.gateway_api import ReasoningPreferenceBody
    result=asyncio.run(gateway_api.put_reasoning_preference(
        ReasoningPreferenceBody(effort="max"),alice
    ))
    assert result["effort"]=="max"
    assert prefs._load_for_user("alice")["default_reasoning_effort"]=="max"
    assert prefs._load_for_user("bob")["default_reasoning_effort"]=="low"
    assert asyncio.run(gateway_api.get_reasoning_preference(bob))["effort"]=="low"
    auto=asyncio.run(gateway_api.put_reasoning_preference(
        ReasoningPreferenceBody(effort="auto"),alice
    ))
    assert auto["effort"]=="auto" and prefs._load_for_user("alice")["default_reasoning_effort"]=="auto"



def test_reasoning_update_preserves_newer_preferences_from_another_client(tmp_path, monkeypatch):
    from routes import gateway_api, prefs_routes

    store = tmp_path / "preferences.json"
    monkeypatch.setattr(prefs_routes, "PREFS_FILE", str(store))
    monkeypatch.setattr(gateway_api, "_require_owner", lambda request: request.owner)
    prefs_routes.set_user_preference("alice", "theme", "old-theme")
    snapshot = prefs_routes._load_for_user("alice")
    prefs_routes.set_user_preference("alice", "theme", "current-theme")
    prefs_routes.set_user_preference("bob", "default_reasoning_effort", "low")
    # Simulate an obsolete copy taken before another client saved its theme.
    monkeypatch.setattr(prefs_routes, "_load_for_user", lambda owner: dict(snapshot))
    reply = asyncio.run(gateway_api.put_reasoning_preference(
        gateway_api.ReasoningPreferenceBody(effort="max"), SimpleNamespace(owner="alice"),
    ))
    assert reply["effort"] == "max"
    assert json.loads(store.read_text(encoding="utf-8"))["_users"] == {
        "alice": {"theme": "current-theme", "default_reasoning_effort": "max"},
        "bob": {"default_reasoning_effort": "low"},
    }


def test_reasoning_update_with_unavailable_store_fails_closed(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from routes import gateway_api, prefs_routes

    store = tmp_path / "preferences.json"
    broken = '{"_users":['
    store.write_text(broken, encoding="utf-8")
    monkeypatch.setattr(prefs_routes, "PREFS_FILE", str(store))
    monkeypatch.setattr(gateway_api, "_require_owner", lambda request: request.owner)
    with pytest.raises(HTTPException) as refusal:
        asyncio.run(gateway_api.put_reasoning_preference(
            gateway_api.ReasoningPreferenceBody(effort="high"), SimpleNamespace(owner="alice"),
        ))
    assert refusal.value.status_code == 503
    assert store.read_text(encoding="utf-8") == broken


def test_provider_session_creation_does_not_snapshot_account_effort():
    import inspect
    from core.models import Session
    assert "reasoning_effort" in inspect.signature(Session).parameters
    session=Session(id="x",name="Test",endpoint_url="https://gateway.example.com/v1",model="foo")
    assert session.reasoning_effort is None


def test_cli_exposes_same_gateway_command(monkeypatch):
    import pathlib,sys
    package_root=pathlib.Path(__file__).resolve().parents[1]/"packages/mnerys-cli"
    monkeypatch.syspath_prepend(str(package_root))
    from mnerys_cli.cli import build_parser
    args=build_parser().parse_args(["reasoning","max","--json"])
    assert args.command=="reasoning" and args.level=="max" and args.json is True
    assert build_parser().parse_args(["reasoning"]).level is None
