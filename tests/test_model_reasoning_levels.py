"""Documented effort controls and safe provider-specific reasoning defaults."""
from types import SimpleNamespace

import pytest

from src.model_reasoning_levels import (
    supported_reasoning_levels,
    validate_model_reasoning_effort,
)
from src.llm_core import _apply_deepseek_v4_reasoning_defaults


def test_freeinference_deepseek_flash_levels_are_available():
    levels = supported_reasoning_levels(
        "deepseek-v4-flash", "https://freeinference.org/v1/chat/completions"
    )
    assert set(("none", "low", "high", "max")).issubset(levels)
    assert validate_model_reasoning_effort(
        "deepseek-v4-flash", "max", "https://freeinference.org/v1/chat/completions"
    ) == "max"
    assert validate_model_reasoning_effort(
        "deepseek-v4-flash", "invalid", "https://freeinference.org/v1/chat/completions"
    ) is None


def test_provider_reported_metadata_is_authoritative():
    assert supported_reasoning_levels(
        "local-model", "https://other.example/v1",
        reported={"supported_reasoning_levels": ["low", "high"]},
    ) == ["low", "high"]
    assert supported_reasoning_levels(
        "local-model", "https://other.example/v1",
        reported={"effort": {"supported_levels": ["medium", "high"]}},
    ) == ["medium", "high"]


def test_catalog_real_lists_are_not_stringified(monkeypatch):
    import src.model_metadata as module
    monkeypatch.setattr(
        module, "cached_reasoning_metadata",
        lambda *a, **kw: {
            "reasoning": True,
            "reasoning_options": [{"type": "effort", "values": ["low", "max"]}],
        },
    )
    assert supported_reasoning_levels(
        "unlisted-reasoning-model", "https://someprovider.example/v1"
    ) == ["low", "max"]


def test_picker_never_probes_remote_context_during_reasoning_lookup(monkeypatch):
    import src.model_metadata as metadata
    import src.model_context as context
    def forbidden(*args, **kwargs):
        raise AssertionError("Model list triggered context or network discovery")
    monkeypatch.setattr(metadata, "resolve_model_metadata", forbidden)
    monkeypatch.setattr(context, "get_context_length_known", forbidden)
    # Unknown OpenAI-compatible models must not trigger remote probing.
    for i in range(40):
        assert supported_reasoning_levels(
            f"unlisted-model-{i}", "https://gateway.example.com/v1"
        ) == []


@pytest.mark.parametrize(("setting", "mode", "expected"), (
    ("max", "on", "max"),
    ("high", "on", "high"),
    ("low", "on", "low"),
    ("none", None, "none"),
    ("max", "off", "none"),
    (None, "off", "none"),
    (None, "on", "high"),
))
def test_deepseek_v4_freeinference_wire_config(setting, mode, expected):
    payload = {"model": "deepseek-v4-flash", "stream": True}
    _apply_deepseek_v4_reasoning_defaults(
        payload, "https://freeinference.org/v1/chat/completions",
        "deepseek-v4-flash", mode, setting,
    )
    assert payload["reasoning_effort"] == expected
    assert payload["thinking"] == {
        "type": "disabled" if expected == "none" else "enabled"
    }


@pytest.mark.parametrize(("url", "model"), (
    ("https://not-freeinference.org/v1/chat/completions", "deepseek-v4-flash"),
    ("https://freeinference.org.evil.example/v1/chat/completions", "deepseek-v4-flash"),
    ("https://openai.example/v1/chat/completions", "deepseek-v4-flash"),
    ("https://freeinference.org/v1/chat/completions", "other-model"),
))
def test_undocumented_routes_get_no_vendor_only_fields(url, model):
    payload = {"model": model}
    _apply_deepseek_v4_reasoning_defaults(payload, url, model, "on", "max")
    assert payload == {"model": model}


def test_deepseek_default_without_explicit_override_is_not_off():
    payload = {"model": "deepseek-v4-flash"}
    _apply_deepseek_v4_reasoning_defaults(
        payload, "https://freeinference.org/v1/chat/completions",
        "deepseek-v4-flash",
    )
    assert payload["thinking"]["type"] == "enabled"
    assert payload["reasoning_effort"] != "none"


def test_invalid_effort_does_not_enter_provider_wire():
    payload = {"model": "deepseek-v4-flash"}
    _apply_deepseek_v4_reasoning_defaults(
        payload, "https://freeinference.org/v1/chat/completions",
        "deepseek-v4-flash", "on", "hacks",
    )
    assert payload["reasoning_effort"] in {"high", "max"}


def test_model_profile_exposes_freeinference_deepseek_thinking():
    from src.model_profiles import supports_user_thinking_toggle
    assert supports_user_thinking_toggle("deepseek-v4-flash")
    assert not supports_user_thinking_toggle("model-without-thinking")
