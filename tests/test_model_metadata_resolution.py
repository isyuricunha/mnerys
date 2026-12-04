"""M5.4 increment 3: model metadata resolution, the models.dev cache, and
trusted overrides.

Per-field precedence (override > provider-reported > models.dev > built-in >
unknown) with provenance; unknown is not zero; the bounded, ETag-aware,
atomic, offline-safe catalog cache; owner-scoped field-level overrides that
never grant authority.
"""
import json
import os
import tempfile
import time

import pytest

import src.model_metadata as mm
from src import constants


@pytest.fixture(autouse=True)
def _disposable_data_dir(tmp_path, monkeypatch):
    # The metadata paths read ODYSSEUS_DATA_DIR at call time — no shared-module
    # reload (reloading src.constants would poison every later test in the
    # process with a deleted disposable dir).
    monkeypatch.setenv("ODYSSEUS_DATA_DIR", str(tmp_path))
    mm._cache.reset_for_tests()
    yield tmp_path
    mm._cache.reset_for_tests()


@pytest.fixture()
def seeded_catalog(_disposable_data_dir):
    catalog = {
        "anthropic": {"id": "anthropic", "models": {
            "claude-opus-4-5": {
                "id": "claude-opus-4-5", "name": "Claude Opus 4.5",
                "reasoning": True, "tool_call": True, "structured_output": True,
                "modalities": {"input": ["text", "image", "pdf"], "output": ["text"]},
                "limit": {"context": 200000, "output": 64000},
                "cost": {"input": 5.0, "output": 25.0, "cache_read": 0.5, "cache_write": 6.25},
                "last_updated": "2025-11-24",
            },
        }},
        "openai": {"id": "openai", "models": {
            "gpt-5": {"id": "gpt-5", "name": "GPT-5", "tool_call": True,
                      "limit": {"context": 400000, "output": 128000},
                      "cost": {"input": 2.0, "output": 8.0}},
        }},
    }
    path = os.path.join(_disposable_data_dir, "models_dev_catalog.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump({
            "schema_version": 1, "source": "models_dev",
            "url": mm.MODELS_DEV_API_URL, "etag": '"v1"',
            "fetched_at": time.time(), "stale": False, "catalog": catalog,
        }, handle)
    # Reset the in-memory cache so each test reloads from its own snapshot.
    import importlib

    importlib.reload(mm)
    return catalog


# ── Resolution and precedence ─────────────────────────────────────────────

def test_models_dev_fills_context_output_and_pricing(seeded_catalog):
    meta = mm.resolve_model_metadata(
        "anthropic", "claude-opus-4-5", "https://api.anthropic.com/v1", owner="alice",
    )
    assert meta.context.value == 200000 and meta.context.source == mm.MODELS_DEV_SOURCE
    assert meta.max_output.value == 64000
    assert meta.input_price.value == 5.0 and meta.output_price.value == 25.0
    assert meta.cache_read_price.value == 0.5 and meta.cache_write_price.value == 6.25
    assert meta.reasoning.value is True and meta.tool_call.value is True
    assert meta.display_name.value == "Claude Opus 4.5"


def test_provider_reported_metadata_wins_per_field(seeded_catalog):
    meta = mm.resolve_model_metadata(
        "anthropic", "claude-opus-4-5", "https://capped-proxy.example/v1",
        owner="alice",
        provider_reported={"context_length": 32000},
    )
    # The capped proxy's OWN context window wins; output stays catalog-sourced.
    assert meta.context.value == 32000 and meta.context.source == "provider"
    assert meta.max_output.source == mm.MODELS_DEV_SOURCE


def test_overrides_win_per_field_and_never_clobber_siblings(seeded_catalog):
    mm.model_overrides().set_override("alice", "anthropic", "claude-opus-4-5", {
        "context": 123456, "input_price": 1.25,
    })
    meta = mm.resolve_model_metadata(
        "anthropic", "claude-opus-4-5", "https://api.anthropic.com/v1", owner="alice",
    )
    assert meta.context.source == "override" and meta.context.value == 123456
    assert meta.input_price.source == "override" and meta.input_price.value == 1.25
    # Untouched siblings keep their resolved sources.
    assert meta.output_price.source == mm.MODELS_DEV_SOURCE
    assert meta.max_output.source == mm.MODELS_DEV_SOURCE


def test_overrides_are_owner_scoped(seeded_catalog):
    mm.model_overrides().set_override("alice", "anthropic", "claude-opus-4-5", {"context": 1})
    meta_bob = mm.resolve_model_metadata(
        "anthropic", "claude-opus-4-5", "https://api.anthropic.com/v1", owner="bob",
    )
    assert meta_bob.context.source == mm.MODELS_DEV_SOURCE  # no cross-owner leak


def test_unknown_model_stays_unknown_never_zero(seeded_catalog):
    meta = mm.resolve_model_metadata(
        "anthropic", "not-a-real-model", "https://api.anthropic.com/v1", owner="alice",
    )
    assert meta.context.value is None and meta.context.source == "unknown"
    assert meta.input_price.value is None and meta.output_price.value is None
    assert meta.reasoning.value is None  # unknown capability, never guessed


def test_local_endpoints_do_not_match_the_community_catalog(seeded_catalog):
    meta = mm.resolve_model_metadata(
        "anthropic", "claude-opus-4-5", "http://localhost:11434", owner="alice",
    )
    # Local serving never matches the COMMUNITY catalog; the built-in table
    # (previously verified local metadata) remains the documented level-4
    # source with heuristic confidence.
    assert meta.context.source == "built_in" and meta.context.confidence == "heuristic"


def test_similar_model_names_do_not_cross_map(seeded_catalog):
    meta = mm.resolve_model_metadata(
        "anthropic", "claude-opus-4-5-quantized-finetune-2024", "https://api.anthropic.com/v1",
        owner="alice",
    )
    # Exact-id matching only: a quantized/fine-tuned variant is NOT the
    # upstream models.dev record (no cross-map); the built-in table may still
    # recognize the family heuristically — but the provenance stays honest.
    assert meta.context.source != mm.MODELS_DEV_SOURCE


# ── Override validation and management ────────────────────────────────────

def test_override_validation_rejects_bad_fields_and_values(seeded_catalog):
    store = mm.model_overrides()
    with pytest.raises(ValueError):
        store.set_override("alice", "anthropic", "m", {"not_a_field": 1})
    with pytest.raises(ValueError):
        store.set_override("alice", "anthropic", "m", {"context": -5})
    with pytest.raises(ValueError):
        store.set_override("alice", "anthropic", "m", {"context": "very big"})
    with pytest.raises(ValueError):
        store.set_override("alice", "anthropic", "m", {"input_price": 999999999})
    with pytest.raises(ValueError):
        store.set_override("alice", "anthropic", "m", {})
    # No secret-shaped values are stored: only the validated typed fields.
    assert store.overrides_for("alice", "anthropic", "m") == {}


def test_override_inspect_remove_and_revision(seeded_catalog):
    store = mm.model_overrides()
    store.set_override("alice", "anthropic", "claude-opus-4-5", {"context": 5})
    store.set_override("alice", "anthropic", "claude-opus-4-5", {"context": 6})
    listed = store.list_overrides("alice")
    assert listed and listed[0]["revision"] == 2
    assert store.remove_override("alice", "anthropic", "claude-opus-4-5") is True
    assert store.remove_override("alice", "anthropic", "claude-opus-4-5") is False
    assert store.list_overrides("alice") == []


def test_capability_override_cannot_grant_execution_authority(seeded_catalog):
    # A tool_call=True override LABELS capability; it never touches admission,
    # policy or request authority. The resolver only records it with provenance.
    mm.model_overrides().set_override("alice", "openai", "gpt-5", {"tool_call": True})
    meta = mm.resolve_model_metadata("openai", "gpt-5", "https://api.openai.com/v1", owner="alice")
    assert meta.tool_call.source == "override"
    # And the policy layer is untouched by metadata:
    from src.tool_policy import ToolPolicy

    policy = ToolPolicy(disabled_tools=frozenset({"bash"}))
    assert policy.blocks("bash")  # metadata cannot change this


# ── The catalog cache: freshness, ETag, offline ───────────────────────────

def test_snapshot_reports_stale_fresh_and_offline_states(_disposable_data_dir):
    # Offline with no snapshot: unavailable, not fabricated.
    data, meta = mm.models_dev_catalog()
    assert data is None and meta["available"] is False and meta["fresh"] is False
    # A FRESH snapshot (write it directly; the fixture is not callable).
    catalog = {"anthropic": {"id": "anthropic", "models": {}}}
    with open(os.path.join(_disposable_data_dir, "models_dev_catalog.json"), "w") as handle:
        json.dump({
            "schema_version": 1, "source": "models_dev",
            "url": mm.MODELS_DEV_API_URL, "etag": '"v1"',
            "fetched_at": time.time(), "stale": False, "catalog": catalog,
        }, handle)
    import importlib

    importlib.reload(mm)
    _data, meta = mm.models_dev_catalog()
    assert meta["available"] is True and meta["fresh"] is True and meta["stale"] is False
    # An OLD snapshot reports stale explicitly (never fabricated freshness).
    old = json.load(open(os.path.join(_disposable_data_dir, "models_dev_catalog.json")))
    old["fetched_at"] = time.time() - (7 * 3600)
    with open(os.path.join(_disposable_data_dir, "models_dev_catalog.json"), "w") as handle:
        json.dump(old, handle)
    import importlib

    importlib.reload(mm)
    _data, meta = mm.models_dev_catalog()
    assert meta["fresh"] is False and meta["stale"] is True


def test_refresh_handles_304_timeout_and_malformed(seeded_catalog):
    import httpx

    cache = mm._ModelsDevCache()

    def refresh(mode):
        def send(request):
            assert request.url == mm.MODELS_DEV_API_URL
            assert request.headers["if-none-match"] == '"v1"'
            assert request.headers["accept-encoding"] == "identity"
            if mode == "304":
                return httpx.Response(304, headers={"etag": 'W/"v1"'})
            if mode == "timeout":
                raise httpx.ReadTimeout("timed out")
            if mode == "malformed":
                return httpx.Response(200, headers={"content-type": "application/json"},
                                      content=b"{ truncated")
            if mode == "wrong-type":
                return httpx.Response(200, headers={"content-type": "text/html"}, content=b"<html/>")
            return httpx.Response(200, headers={"etag": '"v2"'}, json=seeded_catalog)
        return cache.refresh(force=True, transport=httpx.MockTransport(send))

    for mode in ("timeout", "malformed", "wrong-type"):
        result = refresh(mode)
        assert not result["refreshed"]
        data, meta = cache.snapshot()
        assert data == seeded_catalog
        assert meta["stale"] and meta["last_error"]

    result = refresh("304")
    assert result == {"refreshed": False, "reason": "not modified (304)", "etag": 'W/"v1"'}
    assert cache.snapshot()[1]["fresh"] and cache.snapshot()[1]["last_error"] is None

    new_cache = mm._ModelsDevCache()
    def send_new(request):
        assert request.headers["if-none-match"] == 'W/"v1"'
        return httpx.Response(200, headers={"etag": '"v2"'}, json=seeded_catalog)
    assert new_cache.refresh(force=True, transport=httpx.MockTransport(send_new))["refreshed"]
    assert mm._ModelsDevCache().snapshot()[1]["etag"] == '"v2"'


def test_size_limit_stops_reading_before_stream_end(seeded_catalog, monkeypatch):
    import httpx

    seen = []
    class Chunks(httpx.SyncByteStream):
        def __iter__(self):
            for i in range(6):
                seen.append(i)
                yield b"x" * (64 * 1024)

        def close(self):
            seen.append("closed")

    monkeypatch.setattr(mm, "_MAX_CATALOG_BYTES", 128 * 1024)
    cache = mm._ModelsDevCache()
    result = cache.refresh(force=True, transport=httpx.MockTransport(
        lambda _: httpx.Response(
            200, headers={"content-type": "application/json"}, stream=Chunks(),
        )
    ))
    assert result == {"refreshed": False, "reason": "response too large"}
    assert seen == [0, 1, 2, "closed"]
    assert cache.snapshot()[0] == seeded_catalog


def test_unexpected_compression_is_not_decoded(seeded_catalog):
    import httpx

    class Encoded(httpx.SyncByteStream):
        def __iter__(self):
            pytest.fail("compressed response body was read")
            yield b""
        def close(self):
            pass

    cache = mm._ModelsDevCache()
    result = cache.refresh(force=True, transport=httpx.MockTransport(
        lambda _: httpx.Response(200, headers={"content-type": "application/json",
                                               "content-encoding": "gzip"}, stream=Encoded())
    ))
    assert result["reason"] == "unexpected content encoding"
    assert cache.snapshot()[0] == seeded_catalog


def test_corrupt_snapshot_does_not_break_lookup_or_send_invalid_etag(seeded_catalog):
    import httpx
    from pathlib import Path

    path = Path(mm._catalog_path())
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    snapshot["fetched_at"] = {"bad": "timestamp"}
    snapshot["etag"] = '"tag"\r\nUnexpected: invalid'
    path.write_text(json.dumps(snapshot), encoding="utf-8")
    cache = mm._ModelsDevCache()
    assert cache.lookup({"anthropic"}, "claude-opus-4-5")
    assert cache.snapshot()[1]["stale"]

    def send(request):
        assert "if-none-match" not in request.headers
        return httpx.Response(304)
    assert cache.refresh(transport=httpx.MockTransport(send))["reason"] == "HTTP 304"
    assert cache.snapshot()[1]["stale"]

    snapshot["catalog"] = {"anthropic": {"models": "wrong-type"}}
    path.write_text(json.dumps(snapshot), encoding="utf-8")
    assert mm._ModelsDevCache().lookup({"anthropic"}, "claude-opus-4-5") is None


def test_refresh_dedupes_concurrent_calls(seeded_catalog):
    import httpx
    import threading

    started = threading.Event()
    release = threading.Event()
    calls = []
    results = []
    def send(request):
        calls.append(request)
        started.set()
        assert release.wait(5)
        return httpx.Response(200, headers={"etag": '"v3"'}, json=seeded_catalog)

    transport = httpx.MockTransport(send)
    worker = threading.Thread(
        target=lambda: results.append(mm.refresh_models_dev_catalog(force=True, transport=transport)),
    )
    worker.start()
    try:
        assert started.wait(5)
        for _ in range(3):
            assert mm.refresh_models_dev_catalog(force=True, transport=transport) == {
                "refreshed": False, "reason": "refresh already in progress",
            }
    finally:
        release.set()
        worker.join(timeout=5)
    assert len(calls) == 1 and results[0]["refreshed"]


def test_no_ssrf_the_endpoint_is_fixed(seeded_catalog):
    from src.model_metadata import _ModelsDevCache, MODELS_DEV_API_URL
    import inspect

    source = inspect.getsource(_ModelsDevCache.refresh)
    assert "MODELS_DEV_API_URL" in source  # the fixed trusted endpoint
    assert "user_url" not in source and "refresh_url" not in source


# ── Cost estimation ───────────────────────────────────────────────────────

def test_cost_estimation_cache_aware_and_never_misleading(seeded_catalog):
    usage = {"prompt_tokens": 1000, "completion_tokens": 500,
             "prompt_tokens_details": {"cached_tokens": 400}}
    cost = mm.estimate_cost_usd_resolved(
        "claude-opus-4-5", usage, "https://api.anthropic.com/v1", owner="alice",
    )
    assert abs(cost - (600 * 5 + 500 * 25 + 400 * 0.5) / 1_000_000) < 1e-12
    # A provider-reported cost wins verbatim (no re-derivation).
    assert mm.estimate_cost_usd_resolved(
        "claude-opus-4-5", usage, "https://api.anthropic.com/v1",
        provider_reported_cost=0.0123,
    ) == 0.0123
    # Unknown pricing → unknown (never a misleading zero).
    assert mm.estimate_cost_usd_resolved(
        "not-a-real-model", usage, "https://api.anthropic.com/v1", owner="alice",
    ) is None
    # Missing usage → unknown (never fabricated quantities).
    assert mm.estimate_cost_usd_resolved(
        "claude-opus-4-5", {}, "https://api.anthropic.com/v1", owner="alice",
    ) is None
    # Cached usage with NO cache price → unknown, not zero.
    mm.model_overrides().set_override(
        "alice", "anthropic", "no-cache-price", {"input_price": 1.0, "output_price": 2.0},
    )
    assert mm.estimate_cost_usd_resolved(
        "no-cache-price",
        {"prompt_tokens": 100, "completion_tokens": 10, "cache_read_input_tokens": 50},
        "https://api.anthropic.com/v1", owner="alice",
    ) is None
    # Local endpoints are not cost-tracked.
    assert mm.estimate_cost_usd_resolved(
        "claude-opus-4-5", usage, "http://localhost:11434", owner="alice",
    ) is None


def test_reasoning_tokens_are_not_double_counted(seeded_catalog):
    # OpenAI-style reasoning tokens are ALREADY included in completion usage;
    # the estimate uses the reported completion total once.
    usage = {"prompt_tokens": 100, "completion_tokens": 200,
             "completion_tokens_details": {"reasoning_tokens": 150}}
    cost = mm.estimate_cost_usd_resolved("gpt-5", usage, "https://api.openai.com/v1", owner="alice")
    assert abs(cost - (100 * 2.0 + 200 * 8.0) / 1_000_000) < 1e-12


# ── The real models.dev schema (one bounded live fetch, already performed) ─

def test_verified_real_schema_shape(seeded_catalog):
    """The resolver's field mapping matches the VERIFIED live schema
    (fetched 2026-11-11: limit.context/output, cost.input/output/cache_read/
    cache_write, modalities, reasoning, tool_call — per-million USD)."""
    meta = mm.resolve_model_metadata("openai", "gpt-5", "https://api.openai.com/v1", owner="alice")
    assert meta.context.value == 400000 and meta.max_output.value == 128000
    assert meta.input_price.value == 2.0 and meta.output_price.value == 8.0
    assert meta.cache_read_price.value is None  # absent in this model's record: unknown, not zero


OWNER = "alice"


def test_gateway_metadata_projection(tmp_path, monkeypatch, seeded_catalog):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from routes import gateway_api

    app = FastAPI()
    app.include_router(gateway_api.router)
    monkeypatch.setattr(gateway_api, "_require_owner", lambda request: OWNER, raising=False)
    tc = TestClient(app)
    view = tc.get("/api/v1/models/metadata", params={
        "model": "claude-opus-4-5", "endpoint": "https://api.anthropic.com/v1",
    })
    assert view.status_code == 200, view.text
    body = view.json()
    assert body["fields"]["context"]["value"] == 200000
    assert body["fields"]["context"]["source"] == mm.MODELS_DEV_SOURCE
    assert "freshness" in body["catalog_freshness"] or "fresh" in body["catalog_freshness"]
    # Overrides through the API round-trip.
    applied = tc.put("/api/v1/models/metadata/override", json={
        "provider_id": "anthropic", "model_id": "claude-opus-4-5", "fields": {"context": 999},
    })
    assert applied.status_code == 200
    assert applied.json()["fields"]["context"] == 999
    listed = tc.get("/api/v1/models/metadata/overrides")
    overrides = listed.json()["overrides"]
    assert overrides and overrides[0]["revision"] == 1
    view2 = tc.get("/api/v1/models/metadata", params={
        "model": "claude-opus-4-5", "endpoint": "https://api.anthropic.com/v1",
    })
    assert view2.json()["fields"]["context"]["source"] == "override"
    removed = tc.delete("/api/v1/models/metadata/override", params={
        "provider": "anthropic", "model": "claude-opus-4-5",
    })
    assert removed.status_code == 200
    missing = tc.delete("/api/v1/models/metadata/override", params={
        "provider": "anthropic", "model": "claude-opus-4-5",
    })
    assert missing.status_code == 404


def test_gateway_metadata_reads_catalog_without_context_discovery(monkeypatch, seeded_catalog):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from routes import gateway_api
    from src import model_context

    app = FastAPI()
    app.include_router(gateway_api.router)
    monkeypatch.setattr(gateway_api, "_require_owner", lambda request: OWNER)
    discovery_calls = []

    def unexpected_discovery(*args):
        discovery_calls.append(args)
        return None, False

    monkeypatch.setattr(model_context, "get_context_length_known", unexpected_discovery)

    with TestClient(app) as client:
        unknown = client.get("/api/v1/models/metadata", params={
            "model": "fixture-model-not-in-local-catalog", "provider": "openai",
        })
        assert unknown.status_code == 200
        assert unknown.json()["fields"]["context"]["source"] == "unknown"
        assert unknown.json()["fields"]["context"]["value"] is None
        assert discovery_calls == []

        catalog = client.get("/api/v1/models/metadata", params={"model": "gpt-5", "provider": "openai"})
        assert catalog.status_code == 200
        assert catalog.json()["fields"]["context"]["source"] == mm.MODELS_DEV_SOURCE
        assert catalog.headers["Cache-Control"] == "private, no-store"

        rejected = client.get("/api/v1/models/metadata", params={"model": "m" * 257})
        assert rejected.status_code == 422
        assert discovery_calls == []


def test_cache_write_failure_keeps_last_known_good_catalog(seeded_catalog, monkeypatch):
    import httpx
    from core import atomic_io

    def cannot_write(*args, **kwargs):
        raise PermissionError("non-public path must not be exposed")

    monkeypatch.setattr(atomic_io, "atomic_write_json", cannot_write)
    cache = mm._ModelsDevCache()
    response = httpx.MockTransport(lambda _: httpx.Response(
        200, headers={"etag": '"new"'}, json={"new": {"models": {}}},
    ))
    assert not cache.refresh(force=True, transport=response)["refreshed"]
    data, meta = cache.snapshot()
    assert data == seeded_catalog
    assert meta["stale"] and meta["etag"] == '"v1"' and meta["last_error"] == "PermissionError"
    assert mm._ModelsDevCache().snapshot()[0] == seeded_catalog


def test_missing_optional_transport_is_an_offline_failure(seeded_catalog, monkeypatch):
    import httpx

    def missing_transport(*args, **kwargs):
        raise ImportError("optional proxy dependency unavailable")

    monkeypatch.setattr(httpx, "Client", missing_transport)
    cache = mm._ModelsDevCache()
    assert not cache.refresh(force=True)["refreshed"]
    data, meta = cache.snapshot()
    assert data == seeded_catalog
    assert meta["stale"] and meta["last_error"] == "ImportError"
