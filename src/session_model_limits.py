"""Session-bound model limits with truthful source provenance.

Owner-scoped registered endpoint is the only allowed metadata probe target.
One brief, bounded and cached /models read per owner/endpoint/credential;
the provider's field values precede models.dev and built-in estimates.
Unknown is None, never an invented unlimited output allowance.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from typing import Any

from src.model_metadata import resolve_model_metadata

_TTL_SECONDS = 600
_TRANSIENT_FAILURE_TTL_SECONDS = 30
_MAX_PROVIDER_RESPONSE = 3 * 1024 * 1024
_cache: dict[tuple[str, str, str, str, str], tuple[float, dict]] = {}
_cache_lock = threading.Lock()


def _positive(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return number if 0 < number <= 20_000_000 else None


def _field(model: dict, keys: tuple[str, ...]) -> int | None:
    for entry in (model, model.get("meta"), model.get("model_extra")):
        if not isinstance(entry, dict):
            continue
        for key in keys:
            found = _positive(entry.get(key))
            if found is not None:
                return found
    return None


_CONTEXT_KEYS = (
    "context_length", "context_window", "max_model_len",
    "max_context_length", "max_input_tokens", "max_seq_len", "n_ctx",
)
_OUTPUT_KEYS = (
    "max_output_tokens", "max_completion_tokens", "max_tokens",
    "output_token_limit",
)


def _extract_model_limits(payload: Any, model_id: str) -> dict:
    if not isinstance(payload, dict):
        return {}
    items = payload.get("data") or payload.get("models") or []
    if not isinstance(items, list):
        return {}
    # Match EXACTLY the selected model. Never borrow limits from similarly
    # named models at another provider or from an unrelated provider alias.
    for entry in items:
        if not isinstance(entry, dict):
            continue
        if entry.get("id", entry.get("name")) != model_id:
            continue
        result: dict[str, int] = {}
        ctx = _field(entry, _CONTEXT_KEYS)
        output = _field(entry, _OUTPUT_KEYS)
        if ctx is not None:
            result["context_length"] = ctx
        if output is not None:
            result["max_output_tokens"] = output
        return result
    return {}


def _registered_endpoint(session, owner: str):
    """Read a permitted registered endpoint, never a caller-supplied URL."""
    endpoint_id = str(getattr(session, "endpoint_id", "") or "").strip()
    if not endpoint_id:
        return None
    from core.database import ModelEndpoint, SessionLocal
    from src.auth_helpers import owner_filter
    from src.endpoint_resolver import build_chat_url, same_endpoint_base

    with SessionLocal() as db:
        row = owner_filter(
            db.query(ModelEndpoint).filter(
                ModelEndpoint.id == endpoint_id,
                ModelEndpoint.is_enabled == True,  # noqa: E712
            ), ModelEndpoint, owner,
        ).first()
        if not row:
            return None
        base = str(row.base_url or "")
        if not base or not same_endpoint_base(
            getattr(session, "endpoint_url", ""), build_chat_url(base),
        ):
            return None
        # Extract only the local data needed after closing DB; never return
        # credentials in a client-visible response or log.
        return {"id": str(row.id), "base": base, "key": row.api_key or ""}


def _fetch_provider_limits(base: str, api_key: str, model: str) -> dict | None:
    """Metadata only: None is a transient failure, {} is missing metadata."""
    from src.endpoint_resolver import build_headers, build_models_url
    from src.llm_core import _detect_provider

    provider = _detect_provider(base)
    if provider == "chatgpt-subscription":
        return {}
    url = build_models_url(base)
    if not url:
        return {}
    headers = build_headers(api_key, base)
    if provider == "anthropic":
        headers["anthropic-version"] = "2023-06-01"
        if api_key:
            headers["x-api-key"] = api_key
    import httpx
    try:
        probe = httpx.Client(timeout=3.0, follow_redirects=False)
    except ImportError:
        # A configured transport such as SOCKS can need an optional package.
        # Do not bypass the proxy or turn an optional metadata read into a 500.
        return {}
    try:
        with probe as client:
            with client.stream("GET", url, headers=headers) as response:
                if response.status_code != 200:
                    if response.status_code in (502, 503, 504) and "retry-after" not in response.headers:
                        return None
                    return {}
                length = response.headers.get("content-length")
                if length and int(length) > _MAX_PROVIDER_RESPONSE:
                    return {}
                body = bytearray()
                for chunk in response.iter_bytes():
                    body.extend(chunk)
                    if len(body) > _MAX_PROVIDER_RESPONSE:
                        return {}
        return _extract_model_limits(json.loads(body), model)
    except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError):
        return None
    except (httpx.HTTPError, ValueError, TypeError, OSError):
        return {}


def _provider_limits_for_session(session, owner: str) -> dict:
    endpoint = _registered_endpoint(session, owner)
    if not endpoint:
        return {}
    model = str(getattr(session, "model", "") or "").strip()
    key_fingerprint = hashlib.sha256(endpoint["key"].encode("utf-8")).hexdigest()[:16]
    cache_key = (owner, endpoint["id"], endpoint["base"], model, key_fingerprint)
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(cache_key)
        if hit and now < hit[0]:
            return dict(hit[1])
    fields = _fetch_provider_limits(endpoint["base"], endpoint["key"], model)
    ttl = _TRANSIENT_FAILURE_TTL_SECONDS if fields is None else _TTL_SECONDS
    published = fields or {}
    with _cache_lock:
        now = time.monotonic()
        current = _cache.get(cache_key)
        # A slower failed read must not replace a concurrently verified result.
        if fields is None and current and now < current[0] and current[1]:
            return dict(current[1])
        if len(_cache) >= 1024 and cache_key not in _cache:
            _cache.clear()
        _cache[cache_key] = (now + ttl, dict(published))
    return published


def clamp_output_override(requested: int, provider_cap: int | None) -> int:
    """Bound an explicit setting by known provider output, or the old safe cap."""
    verified = _positive(provider_cap)
    maximum = min(131072, verified) if verified else 32768
    return max(1, min(int(requested), maximum))


def output_budget_for_session(session, owner: str) -> int:
    """Bound a saved per-session output allowance by actual model capability.

    Zero retains the provider-default semantics. Call from an async route
    through asyncio.to_thread (provider discovery is bounded and cached).
    """
    configured = _positive(getattr(session, "max_tokens_override", None))
    if configured is None:
        return 0
    limits = limits_for_session(session, owner)
    output = limits["max_output_tokens"]
    return min(configured, output, 131072) if output else min(configured, 32768)


def limits_for_session(session, owner: str, *, provider_reported: dict | None = None) -> dict:
    """Shared Web/CLI/TUI limit projection, only from the selected session."""
    from src.llm_core import _detect_provider

    model = str(getattr(session, "model", "") or "").strip()
    url = str(getattr(session, "endpoint_url", "") or "")
    if not model or not url:
        return {
            "context_length": None, "context_source": "unknown",
            "max_output_tokens": None, "max_output_source": "unknown",
            "max_tokens_override": getattr(session, "max_tokens_override", None),
            "effective_output_tokens": None,
        }
    reported = (
        provider_reported if provider_reported is not None
        else _provider_limits_for_session(session, owner)
    )
    metadata = resolve_model_metadata(
        _detect_provider(url), model, url,
        owner=owner, provider_reported=reported, allow_network=False,
    )
    context = _positive(metadata.context.value)
    output = _positive(metadata.max_output.value)
    configured = _positive(getattr(session, "max_tokens_override", None))
    return {
        "context_length": context,
        "context_source": metadata.context.source if context else "unknown",
        "max_output_tokens": output,
        "max_output_source": metadata.max_output.source if output else "unknown",
        "max_tokens_override": configured,
        "effective_output_tokens": min(configured, output) if configured and output else configured,
    }
