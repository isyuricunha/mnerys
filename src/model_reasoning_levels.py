"""Verified model-level effort controls shared by API, session and Web catalog.

Never reuse the Codex-only catalog for arbitrary providers. Prefer the actual
model metadata; keep a narrow documented DeepSeek V4 fallback when models.dev
has no entry for an OpenAI-compatible proxy (e.g. FreeInference).
"""
from __future__ import annotations

from typing import Any

_DEEPSEEK_V4_LEVELS = ("none", "low", "high", "max")


def supported_reasoning_levels(
    model: str, endpoint_url: str | None = None,
    *, reported: dict[str, Any] | None = None,
) -> list[str]:
    mid = str(model or "").strip()
    leaf = mid.casefold().split("/")[-1]
    if not mid:
        return []

    def normalize(value: Any) -> list[str]:
        if not isinstance(value, (list, tuple)):
            return []
        result: list[str] = []
        for item in value:
            if isinstance(item, dict):
                item = item.get("effort") or item.get("level")
            if not isinstance(item, str):
                continue
            level = item.strip().lower()
            if level in {"none", "low", "medium", "high", "max", "xhigh", "ultra"} and level not in result:
                result.append(level)
        return result

    if isinstance(reported, dict):
        levels = normalize(reported.get("supported_reasoning_levels"))
        if levels:
            return levels
        levels = normalize((reported.get("effort") or {}).get("supported_levels")
                           if isinstance(reported.get("effort"), dict) else None)
        if levels:
            return levels
    from src.chatgpt_subscription import get_chatgpt_model_metadata
    meta = get_chatgpt_model_metadata(mid)
    if meta:
        return normalize(meta.get("supported_reasoning_levels"))
    # The model picker must NEVER trigger network/context probing. The full
    # resolve_model_metadata() resolver may fetch /v1/models to discover
    # context length, which blocked the entire model catalog when a new
    # remote endpoint was slow. Read only the cached models.dev snapshot.
    try:
        from src.model_metadata import cached_reasoning_metadata
        cached = cached_reasoning_metadata(mid, endpoint_url)
        if cached.get("reasoning") is True:
            options = cached.get("reasoning_options") or []
            if isinstance(options, list):
                for option in options:
                    if isinstance(option, dict) and option.get("type") == "effort":
                        levels = normalize(option.get("values"))
                        if levels:
                            return levels
    except Exception:
        pass
    if leaf.startswith(("deepseek-v4-", "deepseek-v4_", "deepseek-v4.")) or leaf == "deepseek-v4":
        return list(_DEEPSEEK_V4_LEVELS)
    return []


def validate_model_reasoning_effort(
    model: str, value: Any, endpoint_url: str | None = None,
) -> str | None:
    raw = str(value or "").strip().lower()
    if not raw or raw == "default":
        return None
    return raw if raw in supported_reasoning_levels(model, endpoint_url) else None
