"""One account-global reasoning preference across Gateway clients and roles.

This module expresses *intent*. The existing provider adapters remain solely
responsible for supported wire fields, and unknown capabilities never imply
an accepted native effort.
"""
from __future__ import annotations

from typing import Optional

CHOICES = ("auto", "off", "low", "medium", "high", "max")


def normalize_preference(value: object) -> str:
    raw = str(value or "").strip().lower()
    if raw in {"", "default"}:
        return "auto"
    if raw == "none":
        return "off"
    if raw in {"xhigh", "ultra"}:
        return "max"
    if raw not in CHOICES:
        raise ValueError("Unsupported reasoning preference")
    return raw


def global_preference(owner: Optional[str] = None) -> str:
    """One owner-scoped preference, shared by Web, CLI, TUI, Utility and Research."""
    from src.settings import get_user_setting
    return normalize_preference(
        get_user_setting("default_reasoning_effort", owner or "", "")
    )


def effective_effort(
    model: str,
    endpoint_url: Optional[str],
    *,
    owner: Optional[str] = None,
    explicit: Optional[str] = None,
) -> Optional[str]:
    """Return only a verified model-supported effort, or None to omit it.

    A non-Auto account preference outranks legacy session/caller defaults.
    Off is translated only for models advertising 'none'; unsupported choices
    never turn into invented provider parameters.
    """
    from src.model_reasoning_levels import supported_reasoning_levels
    # The account-wide choice is the authority for every workload, including
    # existing chats, Utility and Research. Per-session legacy overrides remain
    # effective only while the account preference is Auto.
    global_choice = global_preference(owner)
    supported = set(supported_reasoning_levels(model, endpoint_url))
    if global_choice != "auto":
        requested = global_choice
    else:
        # Old sessions may carry provider-specific 'xhigh'/'ultra' effort,
        # or a manual numeric budget. Those are not account choices; never
        # crash a turn merely because one legacy value is not portable.
        raw = str(explicit or "").strip().lower()
        if raw in {"", "auto", "default"}:
            return None
        requested = "off" if raw == "none" else raw
        if requested not in CHOICES and requested not in supported:
            return None
    if requested in {"off", "none"}:
        return "none" if "none" in supported else None
    if requested in supported:
        return requested

    # Provider-documented normalization: DeepSeek V4 maps medium to high.
    name = str(model or "").casefold().split("/")[-1]
    if name.startswith(("deepseek-v4-", "deepseek-v4_", "deepseek-v4.")):
        if requested == "medium" and "high" in supported:
            return "high"

    # Requested maximum on models without a max mode becomes the highest
    # *advertised* effort, never an unsupported 'max' wire parameter.
    if requested == "max":
        for candidate in ("xhigh", "high", "medium", "low"):
            if candidate in supported:
                return candidate
    return None


def effective_preference_label(model: str, endpoint_url: str, *, owner: Optional[str] = None) -> dict:
    requested = global_preference(owner)
    actual = effective_effort(model, endpoint_url, owner=owner)
    return {
        "requested": requested,
        "applied": actual,
        "status": "provider_default" if requested == "auto" else
                  "supported" if actual == requested else
                  "mapped" if actual else "unsupported",
    }
