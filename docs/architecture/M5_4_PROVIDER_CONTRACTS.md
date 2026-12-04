# M5.4 — Provider Contracts, Protocol Compatibility and Credential Isolation (Increment 1)

The verified, maintainable foundation for Mnerys' multi-provider model system.
ONE provider-independent contract inside the Agent Core/Gateway
(`src/llm_core.py` + `src/endpoint_resolver.py` + `src/gateway_turn_authority.py`);
every adapter translates only the provider wire format.

## Contract layers (one engine, no duplicates)

| Layer | Owner | Where |
| --- | --- | --- |
| Provider identity | wire-protocol family label | `_detect_provider` (hostname/subdomain + the explicit `/v1/messages` path declaration; look-alike hosts never misclassify) |
| Account/credential identity | server-owned rows | `provider_auth_sessions` (OAuth) + `model_endpoints.api_key` (generic keys); account labels distinct from provider/model IDs |
| Protocol + wire adapter | per-family serializers | Chat Completions (default), Anthropic Messages, Ollama native, Responses (chatgpt-subscription), Copilot, OpenRouter/Groq/NVIDIA/Mistral/Cerebras/Featherless/Kimi/OpenCode profiles |
| Endpoint configuration | validated rows | `model_endpoints` (base_url, api_key, kind, is_enabled, pinned models, tool modes) + `build_chat_url`/`build_headers` |
| Model identity + capabilities | per-model metadata | `model_tool_modes` (none/compact/full per model), context/output/pricing metadata (documented as `unknown` when not supplied) |
| Tool schema projection | canonical registry | the ten built-ins (wire projection via `project_tools_for_wire`); MCP names untouched |
| Streaming/response conversion | per-family parsers | SSE assembly, thinking deltas, usage/cache accounting (`extra` carries provider-reported cache/reasoning fields, shape-guarded) |
| Usage accounting | per-candidate | `candidate_request_factory` + per-run usage accumulation |
| Authorization context | Gateway admission | request authority, tool policy, principal — adapters never authorize |

## Provider compatibility matrix (audit result)

Status labels: configured → authentication validated → protocol implemented →
model listed → text verified → tool calling verified → streaming verified →
accepted.

| Provider / adapter | Protocol | Auth | Listing | Tools | Streaming | Reasoning | Coverage |
| --- | --- | --- | --- | --- | --- | --- | --- |
| OpenAI-compatible (default) | Chat Completions | Bearer key | `/v1/models` + pinning | native + textual fallback | SSE + usage/cache extras | provider-reported fields | protocol implemented; text/tools/streaming DET-tested; LIVE text+tools+streaming verified (FreeInference aggregator, M5.2.6/7) |
| Anthropic Messages | `/v1/messages` | `x-api-key` + version header (Bearer converted) | static catalog for anthropic.com; network list for path-declared endpoints | native tool_use/tool_result | SSE events | thinking blocks preserved | protocol implemented + path-declared variant; DET-tested; LIVE text verified |
| Ollama native | `/api/chat` | none (local) | `/api/tags` | native | NDJSON | local reasoning fields | implemented; DET-tested; local endpoints keep KV-cache affinity extras |
| ChatGPT subscription | Responses API | OAuth (device store + refresh locks; reauth/rate-limit errors) | provider metadata (reasoning levels extracted) | native | SSE | reasoning levels + opaque signatures | implemented; DET-tested; LIVE acceptance requires an authorized subscription (not assumed as paid API) |
| Copilot | Chat Completions (GitHub host) | OAuth device flow | `fetch_models` | native | SSE | provider-reported | implemented; DET-tested |
| NVIDIA NIM | OpenAI-compatible | Bearer key | listing | native | SSE | provider-reported | protocol implemented via the default adapter; DET-tested; LIVE needs credentials |
| FreeInference | Chat Completions + Anthropic Messages + Responses routes | Bearer key | `/v1/models` | native + textual | SSE | provider-reported | the M5.2 LIVE acceptance aggregator — two protocol families genuinely exercised; model-side tool compliance is provider-limited (weak free-tier models) |
| Local self-hosted (llama.cpp/LM Studio/vLLM) | OpenAI-compatible | none/explicit | `/v1/models` | native or textual | SSE + cache-prompt affinity | n/a | implemented; DET-tested (local-only extras gated to verified-local hosts) |
| Claude Code CLI login | (integration boundary) | permitted flows only | — | — | — | — | NOT integrated; any future login automation requires the official CLI flows (M5.4+ scope) |

**Honesty rules enforced:** unknown price/limits stay unknown; unknown
capabilities stay unknown unless a trusted configuration overrides them; model
capability checks are separate from user authorization (a tool-capable model
grants no permissions); a subscription is never treated as paid API quota.

## Credential isolation (audited)

- Keys live only in server-owned rows (`model_endpoints.api_key`,
  `provider_auth_sessions`); OAuth refresh uses per-auth locks.
- Model-facing API responses expose `has_key: bool` + a SHA-256 8-hex
  **fingerprint** (stable, non-reversible — `test_api_key_fingerprint_is_stable_and_non_secret`).
- No `api_key`/`Authorization` values are interpolated into logs, exceptions,
  SSE frames or tool results (audited across `llm_core`, the resolvers, the
  session store and the routes).
- Caller-supplied endpoints/headers cannot bypass registered configuration
  (raw endpoint URLs are rejected for non-admin callers); client-provided
  provider IDs resolve through owner-scoped rows only.
- Credential changes cannot redirect a sealed operation (backend-binding
  identity checks — `Approved backend binding changed`).
- Missing credentials fail clearly; local no-key endpoints stay supported when
  explicitly configured as `local`.

## Protocol selection rules (verified)

1. Ollama native (localhost detection).
2. **Explicit `/v1/messages` path declaration** → Anthropic Messages (aggregators/gateways; wire format ONLY).
3. Hostname families (anthropic.com, openrouter, groq, nvidia, moonshot/kimi,
   opencode, featherless, cerebras, mistral) — exact/subdomain matching; a
   look-alike host (`anthropic.com.example`) never misclassifies.
4. ChatGPT-subscription and Copilot OAuth bases (verified predicates).
5. Everything else → the OpenAI-compatible default.

An explicit protocol declaration selects the WIRE FORMAT only; execution,
authorization and auditing remain Gateway-owned.

## Test coverage (increment 1)

- Provider detection/URL building: `tests/test_provider_detection_builders.py`,
  `tests/test_provider_endpoints_url_building.py` (look-alike hosts, `/v1`
  collapse, path-declared Anthropic).
- Protocol serialization: the llm-core fallback/streaming suites
  (`test_llm_core_fallback.py`), tool-mode negotiation (`test_model_tool_modes.py`).
- Credential isolation: the fingerprint test + the endpoint-route suites
  (create/update round-trips never expose the key).
- Live two-protocol acceptance: M5.2's harness (text+tools+streaming through
  Chat Completions and Anthropic Messages).
- The scheduler/endpoint authority suite (provider selection cannot widen
  authority; enabled/visible registration required).


## Increment 3 — model metadata, cache, pricing and trusted overrides (implemented)

`src/model_metadata.py` resolves model metadata with PER-FIELD precedence and
provenance: owner-scoped trusted overrides → authoritative provider-reported
values → the cached models.dev catalog (the FIXED trusted endpoint;
`https://models.dev/api.json`; the schema verified live 2026-11-11 —
`limit.context/output`, `cost.input/output/cache_read/cache_write` priced in
USD per million tokens, `modalities`, `reasoning`, `tool_call`) → the built-in
tables (heuristic) → unknown. Unknown is explicit and never zero. The cache is
bounded (TTL, ETag/If-None-Match conditional requests with 304 handling, atomic
publication, size/type/schema validation, refresh deduplication, offline
operation with explicit stale/fresh status, no billable inference, no SSRF).
Overrides are owner-scoped, validated, inspectable, removable and
revision-counted; they label capabilities but never grant tool execution
authority or alter policy. Exact-id matching only (no variant cross-mapping);
local endpoints never match the community catalog. Cost estimation uses
provider-reported costs when present, prices cached tokens at the cache
dimension (never double-charged), never double-counts reasoning tokens, and
returns UNKNOWN (never a misleading zero) for missing usage/prices.
`GET /api/v1/models/metadata` (+ override list/set/remove + controlled
refresh) exposes the sanitized owner-scoped projection with freshness
provenance. The GET is a private, uncached response over persisted overrides
and local metadata snapshots. An optional endpoint string is only a catalog
hint, not authorization to make a remote call. Missing facts stay unknown;
explicit catalog refresh and registered session capabilities are separate.
Evidence: `tests/test_model_metadata_resolution.py` (18
deterministic tests) + the model (75) and provider (222) suites.


## Increment 4 — native reasoning, effort controls and token accounting (implemented)

`src/reasoning_contract.py` + the Anthropic continuity chain: the streaming
parser captures `thinking`/`redacted_thinking` blocks verbatim (including
`signature_delta` assembly) and emits them to the loop; the assistant history
carries them unmodified; the payload builder replays them FIRST and applies
the per-generation thinking/effort configuration (adaptive + `output_config.effort`
on Claude 4.6+; manual `budget_tokens` with the documented bounds on 4.5-and-
earlier; forced-tool-choice restrictions honored per model). Session-level
effort preferences are server-owned (protected from model text), validated on
both session surfaces, and survive model switches with per-model validation;
non-ChatGPT reasoning models get documented levels from models.dev's
`reasoning_options`. Accounting: no reasoning double-count, no cache double-
charge, missing usage stays unknown, provider-reported cost wins. Evidence:
`tests/test_native_reasoning_contract.py` (14) + the affected round (1213).

## M5.4 implementation and remaining live evidence

The subsequent increments added the owner-scoped
[account pool and fallback contract](PROVIDER_ACCOUNT_POOLS.md), the
bounded models.dev cache and per-field provenance, and
[native reasoning and usage accounting](NATIVE_REASONING.md).
The Gateway, Web, CLI and TUI use the same account reasoning preference
and route-bound model limits. Unknown limits and usage are not treated
as unlimited, free or zero.

These are verified local contracts, not proof of provider availability or
billing. Cooldowns are advisory for configured fallback chains and
in-memory health is not durable policy. The public account observations
view is separate from the internal selection pool. Signed-in Web and
installed CLI can read the same recent observations from the exact
account lifetime bound at Gateway admission, with process-local opaque
labels and no provider URLs, credentials, other owners' activity or raw
failure bodies. Unattributed requests do not create public observations.
This is not a quota check or a provider probe. Provider quotas and cache behavior
still need evidence from actual supported accounts. The official login
flow boundaries remain the same; no integration or authorization is
inferred from having a subscription.

The open acceptance gate is a tested pair of independently authorized
providers, an available local-compatible fallback where applicable, and
confirmed usage, cache, reasoning effort and credential isolation across
the versions used for those runs.

### Running the live tool matrix across independent providers

Use `scripts/dev/live_provider_acceptance.py` with
`MNERYS_LIVE_ACCEPTANCE=1` and `MNERYS_LIVE_REQUIRE_INDEPENDENT=1`.
Inject the following variables from the operator's authorized secret store;
do not paste real values into a command line, report, or commit.

| Target | HTTPS endpoint variable | Model variable | API key variable |
| --- | --- | --- | --- |
| Chat Completions | `MNERYS_LIVE_BASE_URL` (base URL) | `MNERYS_LIVE_CHAT_MODEL` | `MNERYS_LIVE_CHAT_API_KEY` |
| Anthropic Messages | `MNERYS_LIVE_MESSAGES_URL` (full `/messages` URL) | `MNERYS_LIVE_MESSAGES_MODEL` | `MNERYS_LIVE_MESSAGES_API_KEY` |

The independent configuration refuses the same host or credential for both
targets. Different hosts and keys alone do **not** prove independent upstreams:
verify the provider and account separately before counting the result. The
legacy M5.2 shared `MNERYS_LIVE_MODEL` and `MNERYS_LIVE_API_KEY` are accepted
only on one HTTPS origin and never in independent mode.
The existing adapters still construct wire headers in one place; see the
[OpenAI Chat Completions reference](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create)
and [Claude API authentication and versioning](https://platform.claude.com/docs/en/api/overview)
for provider requirements.

The diagnostic emits typed tool outcomes without endpoints, models,
credentials, arbitrary tool output, or provider error text. It uses disposable
storage, ignores an inherited database DSN, disables MCP for its turns, and
approves only matching synthetic Edit/Patch proposals. Check the matrix and
the on-disk effect booleans; an exit code of zero does not prove that every
probe passed. This is the tool-matrix portion of M5.4, not evidence for
production deployment, provider independence, or the remaining acceptance
checks. Offline configuration tests do not run inference.

### Catalog refresh failure behavior

The fixed models.dev URL is read without redirects or credentials supplied by
the application. Refresh requests ask for an uncompressed response and enforce
the 16 MiB body cap during streaming. Conditional GET uses a validated ETag;
a 304 refreshes an existing snapshot's timestamp without replacing its catalog.
Invalid responses and failed writes leave the last valid catalog available
with stale provenance. See [HTTP conditional request semantics](https://www.rfc-editor.org/rfc/rfc9110.html#name-if-none-match).
