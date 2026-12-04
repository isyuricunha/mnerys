# Mnerys Roadmap

> **Mnerys · Built to be yours.**
>
> **Status:** product roadmap and architectural direction, not a list of already shipped features.
> **Source of truth:** this document describes Mnerys itself. The archived [Odysseus roadmap](archive/odysseus/ROADMAP.md) is an inherited historical document and is **not** Mnerys's development plan.

## Product direction

Mnerys is an independent, open-source, self-hosted and modular AI platform. It began with a snapshot of Odysseus, but will own its agent runtime, memory, tools, integrations and user experience. Hermes Agent and OpenClaw are **architectural references, not runtime dependencies**.

**Approved direction:** combine a **Python-based agent core** and straightforward global command installation (inspired by Hermes) with a **central Gateway as the authority for sessions, agent execution and permissions** (inspired by OpenClaw). A CLI, terminal UI (TUI) and web workspace must use the **same application contracts**, not three unrelated agent implementations.

```text
           mnerys (global command)
                     |
         +-----------+-----------+
         |           |           |
        CLI         TUI         Web
         |           |           |
         +-----------+-----------+
                     |
          Mnerys Gateway / API
          auth · sessions · events
          approvals · permissions
                     |
              Mnerys Agent Core
         models · memory · tools
         MCP · skills · workflows
                     |
           Pluggable persistence
            SQLite / PostgreSQL
```

The diagram is a **target architecture**, not a claim that all components are already decoupled.

## Current foundation

| Area | Status | Reality |
| --- | --- | --- |
| Independent Mnerys repository and branding | Implemented foundation | Imported Odysseus code is maintained independently; inherited capabilities still need refactoring |
| Web workspace and initial agents, tools, MCP integrations | Inherited foundation | Existing code is functional in part, but is not yet a unified independent Mnerys Core |
| Private native development preview | Running | Versioned source, systemd and a stable private gateway, with deploy validation and rollback |
| Persistence | Partially implemented | SQLite remains the installation default; PostgreSQL 17 is supported for the primary database and used by the maintainer preview; auxiliary stores remain separate |
| Unified release versioning | Implemented | One version authority: semantic-release tags drive the CLI distribution at build time, and every release attaches a verified, version-matched CLI wheel and sdist |
| Global `mnerys` executable | Implemented | The `mnerys` CLI is packaged (`packages/mnerys-cli`) and every release publishes a verified, version-matched wheel and sdist; install from GitHub Release assets or the repository |
| Mnerys CLI | Implemented | Real console-script package with profiles, remote Gateway turns, a local `serve` mode and explicit exit codes; see [cli.md](cli.md) |
| Mnerys TUI | Implemented | Keyboard-first Textual interface on the same Gateway/Agent Core, sessions, events and approvals; see M4_ACCEPTANCE.md |
| Unified Gateway and permissioned agent core | Planned | Existing interfaces/runtime must be audited and adapted |

See [native preview deployment](deployment/NATIVE_PREVIEW.md) and [PostgreSQL 17 compatibility](deployment/POSTGRESQL17.md) for verified infrastructure details and limitations.

## Milestones

### M1 — Audit and define the shared runtime contract

**Completed for audit and contract design (2026-11-03); not an operational Gateway.** The [M1 exit review](architecture/M1_EXIT_REVIEW.md) records the accepted design scope, test evidence and non-negotiable [M2 delivery gates](architecture/M2_GATEWAY_IMPLEMENTATION_PLAN.md). The [runtime audit](architecture/AGENT_CORE_GATEWAY_M1_AUDIT.md) and [shared contract proposal](architecture/GATEWAY_AGENT_CONTRACT.md) document the extraction strategy.

**Implemented internal seams:** process-local SSE replay cursors, the [M1 regression baseline](architecture/M1_CONTRACT_TEST_BASELINE.md), the [TurnService extraction](architecture/GATEWAY_AGENT_CONTRACT.md#m1-incremental-implementation-internal-turnservice-seam), [typed principal/session admission](architecture/GATEWAY_AGENT_CONTRACT.md#m1-incremental-implementation-trusted-principal-and-session-admission), [read-only ownership repository plus account privilege limits](architecture/GATEWAY_AGENT_CONTRACT.md#m1-incremental-implementation-ownership-lookup-and-privilege-limits), and a [shared persisted-message preparation boundary](architecture/SESSION_WRITER_INVENTORY.md#incremental-live-compatibility-extraction-message-preparation). Existing Web run controls require an admitted session. The inherited SessionManager, history replacement and background-job delivery now share message serialization, but still own their existing transactions and unversioned writes. The source-of-truth database and hardened tool dispatcher remain unchanged; global/model/intent policy orchestration still follows inherited paths.

**Implemented as isolated prototypes only:** [revision- and incarnation-fenced, owner-scoped session metadata/message updates](architecture/SESSION_REVISION_MIGRATION.md), [atomic background-job delivery and cache reconciliation](architecture/SESSION_WRITER_INVENTORY.md#experimental-fenced-delivery-and-cache-reconciliation) have passing disposable SQLite/PostgreSQL 17 tests for concurrency, idempotency, rollback and synthetic migration preview. The [writer inventory](architecture/SESSION_WRITER_INVENTORY.md) maps remaining legacy integration paths. Live compatibility fixes now prevent failed transcript replacements from publishing uncommitted IDs, roll back single-message cache appends when persistence fails, isolate unmanaged Session objects from the process-wide persistence manager, and keep agent session-tool metadata cache updates post-commit and owner-matched. Agent rename no longer makes an unnecessary second, unscoped database write. **None of the revision-fenced prototypes are enabled** against the live Session or job schemas; full migrations, backups/restores and all-writer integration are still required.

**Deferred to M2 and later milestones:** the operational authenticated Gateway/API, full owner-scoped session CRUD/revision repository, extracted model/intent/context orchestration, durable turn/event/approval records, persistent fencing, cross-client integration and end-to-end acceptance tests. The proposed contract is a design artifact, not a shipped API.

- Inventory existing agent loop, model adapters, tool execution, MCP, skills, memory, session state and background jobs.
- Identify coupling to web routes, local files, storage, environment variables and global singletons.
- Define interfaces between **Gateway/API**, **agent core**, **persistence**, **tools/permissions** and **clients**; keep infrastructure and provider integrations optional.
- Specify canonical session, agent, turn, event and tool-approval contracts; support resumable streams and explicit cancellation.
- Reuse working imported capabilities where justified, with regression tests and backward-compatible migrations rather than a wholesale rewrite.

**M1 design exit:** the audited runtime boundaries, proposed reusable contract, authorization invariants, writer/migration map and bounded regression baseline are documented and tested as described in the [exit review](architecture/M1_EXIT_REVIEW.md). **Runtime proof that two real adapters share a permissioned, restart-safe Gateway is an explicit M2 acceptance gate**, not a claim made by this milestone. Existing Web/session compatibility remains mandatory during implementation.

### M2 — Mnerys Agent Core and Gateway

**In progress — M2.1 through M2.5 implemented, published, rolled out to
the private preview, and the Web execution path is now the shared
Gateway composition (November 6, 2026).** The authorized preview
rollout applied both migrations to the PostgreSQL 17 primary database
after a verified backup and isolated restore test, deployed the
published revision with all native runner checks passing, and the owner
validated the logged-in chat before the authorized
`MNERYS_M21_WEB_CORE_CUTOVER` activation; the composition now serves
the preview's Web chat and Agent turns end to end.

**M2.1 (authoritative internal turn boundary).** One owner-admitted,
transport-neutral turn composer now covers the full production Web feature
set: server-selected context features (memory, RAG, web, incognito), a
bounded multimodal attachment profile with post-preprocess identity
rechecks, active-email review context, presets/thinking/reasoning/tool
budget options, plan/compare/search context, generalized persisted native
tool surfaces, and a typed display event contract (`thinking.delta`,
`agent.step`, `turn.control`, `sources.web`) with an optional trusted
`client.frame` passthrough and a fail-closed browser serializer. The actual
`/api/chat_stream` route can run ordinary chat/agent turns through
`GatewayTurns.compose_web_turn` behind the disabled-by-default
`MNERYS_M21_WEB_CORE_CUTOVER` switch, with the legacy chain preserved
verbatim. A controlled real-provider acceptance turn passed through the
composer against the private preview's authorized NVIDIA NIM endpoint.
Evidence: [M2.1 exit gate](architecture/M2_1_EXIT_GATE.md).

**M2.2 (durable session writers and concurrency).** Session
revision/incarnation fencing is integrated across the inherited
SessionManager (appends, truncation, replacement, renames, archives,
importance, touches, empty-session cleanup, fresh incarnations on create)
and background job delivery (origin-incarnation registration, recreated
session discard, guarded counter updates). The additive schema and its
explicit, approval-gated migration are implemented; unmigrated rows keep
the legacy write path. Disposable SQLite and PostgreSQL 17 suites cover
concurrency, owner transfer, recreate, fresh-interpreter restart and
legacy compatibility, and a disposable PG17 backup/restore drill preserves
the fenced schema. Plan: [session revision migration](architecture/SESSION_REVISION_MIGRATION.md).

**M2.3 (durable turns, events, approvals).** Owner-scoped turn records,
ordered versioned sanitized events with immutable per-turn sequences and
explicit gaps, exactly-once deterministic terminals, sealed one-use
approval records bound to owner/session/incarnation/turn/tool/digest/
resource/authority with expiry, idempotency keys, restart-safe reads and
bounded retention pruning are implemented under an explicit migration.
The typed adapter and approval decision boundary persist through the same
store when enabled. Documentation: [durable turns](architecture/M2_3_DURABLE_TURNS.md).

**M2.4 (authenticated Gateway API).** The versioned `/api/v1` contract is
implemented: authenticated owner-scoped turns with idempotent creation,
snapshots, sanitized ordered SSE replay, exact-turn cancellation, one-use
approval decisions through the shared sealed store (delegated tokens
refused by design), owner-scoped session listing and capability discovery
that never grants rights. The Web adapter and an independent scripted
remote client (httpx only, no server/DB/loop imports) share the same
Gateway facade, detached run manager and durable records; no parallel
agent or permission path was introduced. The Web application keeps its
existing authenticated endpoints; the v1 router is available for the
authorized control-plane rollout.

- Establish a reusable **Python Agent Core** for model invocation, agent lifecycle, tool execution, memory, MCP, skills and workflow coordination.
- Make the **Gateway** the central authority for remote clients: authentication, session ownership, agent/turn management, streaming events, tool permissions and auditable approvals.
- Support local and remote model providers with configurable integrations and explicit failure states.
- Ensure background jobs, agent tools and client requests obey the same authorization rules; never trust a UI or CLI client as the permission authority.
- Separate persistence from deployments. Support SQLite by default and PostgreSQL where verified, while tracking remaining auxiliary-store migrations explicitly.

**Done when:** a controlled agent turn can be started, observed, approved/denied, resumed or cancelled through the same tested Gateway contract consumed by clients.

### M3 — Global `mnerys` CLI and packaging

**Operationally verified (November 6, 2026).** The `mnerys` command is a
real Python console-script package (`packages/mnerys-cli`) with `httpx` as
its only runtime dependency; remote-only installs carry no web server,
database stack or agent runtime. It supports per-user installation (`uv
tool install`, or `pip install .`), named profiles with restrictive
credential storage, a remote mode against the authenticated Gateway API
v1 (chat streaming with terminal events and cancellation, discovery,
doctor), a local mode (`mnerys serve` boots the same application the
preview runs, and local chat uses the identical Gateway contract),
explicit exit codes, and clean install/upgrade/uninstall. The private
preview runs the authorized M3 revision with API v1 mounted on the real
application; an installed CLI completed authenticated, provider-backed
turns (including PT-BR and Unicode), cancellation, persistence, turn
records, ownership isolation and idempotency checks against that live
Gateway. Public PyPI publication remains a separate future decision;
until then the package installs from the repository or the release assets
published with every release.

**Done when:** a fresh user-level install exposes `mnerys` on the PATH,
supports a real authenticated remote chat/agent turn, and uninstalls
cleanly without disturbing server data. Verified; see [CLI
documentation](cli.md) and the [M3 acceptance
evidence](architecture/M3_ACCEPTANCE.md).

### M4 — First-party terminal UI (TUI)

**Complete.** The implementation baseline is recorded in
[M4_TUI_IMPLEMENTATION_PLAN.md](architecture/M4_TUI_IMPLEMENTATION_PLAN.md)
(framework decision: **Textual 8.x**; architecture, streaming model,
security model and acceptance matrix). Submilestones below are formal:
each completes only when its exit gate passes with evidence; ordinary
commits are not milestones.

- **M4.1 Gateway client surface:** owner-admitted v1 endpoints for session
  creation, session metadata + persisted history, approval inspection and
  the session model preference; async client methods in the CLI package.
  *Gate:* negative admission tests against the real router and the CLI's
  session-creation path working against it.
- **M4.2 TUI foundation:** Textual app shell, `mnerys` interactive entry,
  `mnerys tui [--profile]`, Eclipse theme, help and shortcut discovery,
  graceful exit, optional `mnerys-cli[tui]` extra. *Gate:* headless
  `run_test` boots the installed wheel's TUI; base install stays
  lightweight.
- **M4.3 Conversation experience:** DONE. Persisted history rendering,
  streamed turns with ordered, idempotent event application, cancellation,
  reconnection with cursor replay, multiline compose, safe Markdown/code
  blocks. *Gate passed:* streaming, cancellation and replay matrix rows and
  the escape-injection tests (see M4_ACCEPTANCE.md).
- **M4.4 Sessions and discovery:** DONE. Session list/create/switch with
  history reload and server-validated model selection. *Gate passed:* Web/TUI
  continuity rows against the real router in isolation (see M4_ACCEPTANCE.md).
- **M4.5 Tools and approvals:** DONE. Tool status rendering, human-readable
  approval cards, decisions through the sealed server store, denial/expiry/
  replay handling. *Gate passed:* approval matrix rows with server authority
  intact (see M4_ACCEPTANCE.md).
- **M4.6 Acceptance, packaging and publication:** DONE. Full acceptance
  matrix evidence, cross-platform CI results, packaging, docs, website and
  the release. *Gate passed:* every M4 exit requirement evidenced; v0.15.1
  published with version-matched wheel and sdist artifacts; website updated.

The TUI uses the same Gateway/session/event contracts as CLI and Web, the
Mnerys visual language (initially **Eclipse**) with terminal-appropriate
contrast and reduced-motion support, and no fork of the agent core or any
independent permission decision.

**Done when:** a user can switch between Web and TUI and continue the same authorized conversation without losing state or bypassing approvals, all gates have evidence, and docs/website reflect the verified implementation.

**M4 stabilization pass (November 2026, post-release):** the private-preview
acceptance of v0.15.2 exposed turn-execution and transcript-consistency
defects; the stabilization fixes (single assistant persistence per turn,
stale running-turn reconciliation at startup, retained typed failure
tracebacks, shared AuthManager for owner checks, lifecycle transcript
invariants proven on disposable SQLite and PostgreSQL 17) shipped in
v0.15.3 and follow-ups; see M4_ACCEPTANCE.md and
DUPLICATE_TRANSCRIPT_INVENTORY.md.

**Runtime reliability pass (November 2026, maintenance after M4):** live
preview evidence tied a Web-answered tool approval to an HTTP 500 while
the agent stayed waiting (the approval continuation arrived with an
empty composer text and the composed turn admitted it too early). The
fixes shipped with the runtime reliability stabilization: approval
continuations compose from the sealed record with real HTTP error
mapping, the gateway model snapshot no longer reads a nonexistent
column, and provider-reported cache/reasoning token counts are visible
end to end (usage events, turn metrics, persisted metadata); see
GATEWAY_AGENT_CONTRACT.md and CACHE_INVENTORY.md. The historical
duplicate-transcript repair itself completed earlier as reversible
logical hiding (see DUPLICATE_TRANSCRIPT_INVENTORY.md).

**Approval continuation repair (preview verified):** a preview
approval reached the process producer but failed because rebinding the same
request made it appear inherited. The repair distinguishes that
rebinding from a child delegation, rechecks claim expiry, and restores the
Gateway's continuation mode and workspace in the Web adapter. Disposable
regressions and the private preview exercise real approved shell execution
and Mistral continuation. Revision `cc76180dac73` also passed the real denial,
persisted-card resolution and HTTP 409 replay checks. The installed CLI and
TUI continued the same provider-backed conversation with two completed
durable v1 turns and no duplicate transcript rows. The complete CI matrix is deferred until
publication. General Web stream replay and pending approvals
remain process-local across server restarts; durable Gateway v1 event records
do not cover that general Web stream. See the
[authority contract](architecture/GATEWAY_AGENT_CONTRACT.md#approval-continuation-authority-preview-verified).

### M5 — Agent capabilities, extensibility and personal experience

**Planned — scope reorganized in November 2026. No M5 submilestone is
complete or published merely because an inherited capability exists.**
This is the new M5 requested after M4: consolidate the agent's behavior
around the single Python Core and authenticated Gateway, improve the
developer loop, then deliver natural filesystem/terminal operation,
Hermes-style approvals, extensible tools, providers, identity/memory,
Telegram, onboarding and automation. Hermes, OpenClaw, Claude Code, Codex
and Gemini CLI are research references, not runtime dependencies.

**Cross-cutting rule:** each implemented capability must use the same
server-enforced authorization and session/turn contracts from CLI, TUI,
Web and Telegram where that client is available. Do not build another
agent engine per client. CLI/TUI/Web exist today; Telegram's first-class
adapter and onboarding remain planned. Preview fixes do not by
themselves complete M5 or release an unverified feature.

#### M5.1 — Fast development loop and recoverable run state

**Complete.** The implementation architecture, security model, and exit
evidence are recorded in
[M5_1_STATE_RECOVERY.md](architecture/M5_1_STATE_RECOVERY.md). The default
local validation command (`scripts/dev/git_validation.py affected`) selects
changed module tests, source-reading fixtures, and reviewed contracts.
Recovery across server restarts and client disconnects is fully implemented:
interrupted runs atomically settle with unknown effects (never auto-replayed),
pending approvals retire as superseded, and historical UI cards project as
unavailable with no restored executable authority.

- Establish a permanent, version-controlled risk-based test policy:
  focused impacted-module and security/negative tests during development,
  relevant AST/exec/compile/required-read fixture checks, static/staged
  pre-commit checks and disposable SQLite/PostgreSQL 17 contract tests.
  Do **not** run all four pytest shards locally for every increment.
  Hosted GitHub CI retains the authoritative full test matrix and
  security jobs after publication; inspect and fix every failing job.
- **Selection-size discipline (increment-4 policy, binding):** inspect the
  affected-test selection size BEFORE executing it. When the selector
  expands toward the whole suite (it selected 1,052 files / 14,619 tests
  for one tool-module change), do not start or restart that run as routine
  validation — select the directly affected focused suites instead and let
  hosted CI run the broad matrix after publication. Reuse an existing
  successful full-local-run as evidence for code that has not changed
  since; run focused tests only for the delta. A full local regression run
  requires a demonstrated need (an architectural change the selector
  cannot scope, a release gate, or a failing broad run being fixed), not
  routine repetition.
- Build and validate a conservative affected-test selector using
  dependency and contract mapping, with an explicit full-suite escape
  hatch. Never weaken assertions or silently skip directly affected
  tests. Native fast hooks already exist and must be preserved.
- Audit Web process-local stream replay, approval queues and Gateway v1
  durability. Persist sanitized turn/event/decision state where needed
  for restart-safe visibility and audit, but never restore executable
  authorization from a UI card, transcript or stale in-memory record.
  Interrupted operations with unknown effects remain **unknown**, not
  automatically replayed. Review cancellation, once-only claims,
  idempotency, expiry, pruning, reconnect and owner isolation.
- Preserve existing SQLite-default/PostgreSQL-17 support, backups and
  rollback; changes to live data require separate authorization.

**Exit gate passed:** tested selective-test workflow, full-CI mapping, and
documented recovery behavior across restart/disconnect (`tests/test_gateway_restart_recovery.py`);
negative authority and isolated durable-storage tests pass.

#### M5.2 — Anthropic-first native tools and safe file edits

- Use **one fixed, provider-independent model-visible tool registry**,
  following Claude Code's names and semantics: `Read`, `Write`, `Edit`,
  `Glob`, `Grep`, `Bash`, `WebFetch`, `WebSearch`, `ToolSearch`
  and `Skill`, as capabilities become available. Every supported model
  sees the same names, descriptions, argument contracts and result
  semantics for each available capability. Do not invent Mnerys-only
  names for these common operations or rename them by model/provider.
- **Only serialize that same registry into each provider's required API
  tool-calling protocol and normalize responses** (Anthropic Messages,
  OpenAI-compatible and other supported transports). These are wire
  format adapters, not tool-name aliases, alternate tool registries or
  separate implementations. Shared Python Gateway execution,
  admission, approvals, permissions and audit remain authoritative.
  Anthropic's versioned API-native `bash`/`text_editor` schemas are
  different from Claude Code's model-visible `Bash`/`Edit` names; do
  not silently substitute them or change the canonical vocabulary.
  Evaluate optional native API optimizations only if the exact public
  tool contract and cross-provider compatibility are preserved.
- Required semantic operations: file read (including line ranges),
  create/write, targeted edit, structured patch, directory listing,
  file-name glob and content search, shell execution, foreground/background
  process control, web search/fetch, browser interaction, and discovery/
  invocation of installed MCP tools and skills. Avoid replacing a safe
  native file operation with an arbitrary shell command.
- Implement directory listing through `Read`/editor `view` and file
  discovery through `Glob`/`Grep`; `Write` must distinguish creating
  a new file from overwriting one, while `Edit` provides precise
  replacement. Structured patch operations must use one documented,
  stable shared contract; do not add model-specific `apply_patch`
  aliases. Background process control, browser and MCP invocation retain
  consistent, documented capabilities rather than masquerading as file
  operations. `ToolSearch` and `Skill` provide discovery and activation;
  discovered MCP tools retain their server-defined namespaced names
  across all providers. MCP standardizes discovery/schema exchange,
  not a universal built-in tool vocabulary.
- File overwrite/edit protection: track a server-trusted, owner/session-
  scoped read baseline or version; reject edits on an unread or changed
  existing file, enforce atomic compare-and-write where supported, and
  provide actionable conflict feedback. Creating a new file is a separate
  operation. Evaluate symlinks, TOCTOU, paths outside CWD, and what claims
  remain enforceable when unrestricted shell commands can also write.
- Advertise only tools actually executable under the current model,
  client, user and mode policy; never fabricate tool calls/results from
  model prose. Validate native function calling, protocol serialization,
  approval routing, result handling, streaming and cache efficiency with
  real providers.

**Increment 1 status (verified):** the canonical registry
(`src/tool_registry.py`, contract in `docs/architecture/M5_2_TOOL_REGISTRY.md`)
is integrated: provider wire projection for tools and history
(`Read`/`Write`/`Edit`/`Glob`/`Grep`/`Bash`/`WebFetch`/`WebSearch`;
`ToolSearch`/`Skill` reserved but unavailable), inbound native-call
validation with legacy/alias/unavailable rejection and model-recoverable
feedback, sealed-approval replay exemption, harmony alias protection for
canonical names, and registry-aware resolution audit — with the existing
handler-keyed authority, approval-fingerprint, resource-binding and dispatch
machinery unchanged. Anthropic wire shape verified against the current
official tool-use documentation.

**Increment 2 status (verified):** server-verified read-before-edit
protection for existing files. `write_file`, `edit_file` and `apply_patch`
mutations of an existing file require a real, successful server-side `Read`
baseline for the same owner and session, bound to the file identity (device,
inode), the full-content SHA-256, and the observation shape (full read, line
range, or derived document text). Partial reads authorize anchored edits only
inside the observed lines and never a full-file overwrite of unread content;
stale, replaced, expired, cross-session and forged baselines are refused with
actionable reread guidance before any byte is written. The validate-then-
mutate sequence is descriptor-pinned: O_NOFOLLOW open through the parent
directory fd, an exclusive flock held across validation and the in-place
rewrite, and post-mutation re-baselining of the exact written content. New
files keep exclusive-creation semantics (an appeared file is never
overwritten). After `bash`/`python` execution every baseline of the
owner/session is invalidated — the contained shell write surface is a
documented boundary of the guarantee, not a silent bypass.

**Increment 3 status (verified):** the canonical tool vocabulary is unified
across every execution path. All textual tool-call formats (fenced blocks,
`<invoke>` DSML, direct XML tags, Qwen/Hermes JSON envelopes, StepFun tokens,
MiniMax `tool_code`, Gemma blocks, `function_model`, `[TOOL_CALL]` blocks,
raw JSON leaks, prose web recovery, the Qwen3 MLX adapter) classify the
model-written name through the one registry on governed turns: exact
canonical spellings resolve with the same argument contracts as native calls,
legacy/alias spellings and unavailable Claude Code names (`ToolSearch`,
`Skill`) become sealed refusal records that never execute, and inherited
plus MCP tools keep their identity and historical conversion. Prompt
vocabulary (tool sections, domain rules, upload hints, recovery/retry
instructions) teaches the canonical names and argument keys. The compact
preview projects its wire request (schemas, history, tool_choice) to
canonical names at its own send boundary and unprojects returned calls onto
the handler-keyed execution contracts before any policy or dispatch step,
sealing registry rejections with truthful non-executed results. One
documented compatibility carve-out remains: the qwen3.8 fine-tuned router
(trained on the legacy vocabulary, no schemas) keeps textual compatibility
mode, with canonical spellings additionally admitted. Two increment-2 gaps
were fixed: new-file creation re-baselines the written content (create→
overwrite/edit flows no longer force a redundant reread) and `apply_patch`
restored universal-newline reading so CRLF files patch again. Remaining for
M5.2: `ToolSearch`/`Skill` implementations, derived-artifact writer
contracts, the qwen3.8 fine-tune-cycle vocabulary refresh, and the
real-provider exit-gate matrix (read/search/edit/patch/shell on at least two
provider API protocols).

**Increment 4 status (verified):** the remaining read-before-edit gap —
derived-artifact writers — is closed by a shared publication boundary
(`src/agent_tools/artifact_publication.py`). `inspect_media` SVG/still/batch/
clip/sidecar exports and `transcribe_media` transcripts no longer write
destination paths directly: generators produce a staged file beside the
destination and publication is one atomic, authorized step. Replacing an
EXISTING user file now requires the same server-verified read baseline as the
text tools (identity + digest, same owner/session, `opaque` observations and
oversized files refuse fail-closed); new artifacts publish exclusively so a
destination that appears mid-generation is never overwritten; symlink and
non-regular destinations are refused, never followed. Internal disposable
caches (the automatic transcript path) publish without a baseline but remain
symlink-safe. `generate_image`/`edit_image` keep server-generated UUID
destinations, now with exclusive creation. Bash/python execution still
invalidates every owner/session baseline, and the derived writers validate
against that same store. The qwen3.8 textual carve-out is verified
unaffected (enforcement is handler-side, not parsing-side). Remaining for
M5.2: `ToolSearch`/`Skill` implementations, the qwen3.8 fine-tune-cycle
vocabulary refresh, and the real-provider exit-gate matrix (read/search/
edit/patch/shell on at least two provider API protocols).

**Increment 5 status (verified):** `ToolSearch` and `Skill` are real
canonical registry tools (`src/agent_tools/discovery_tools.py`). ToolSearch
ranks the turn's policy-admitted inventory snapshot (frozen in the turn
contract) by case-insensitive regex over names/descriptions/arguments with
deterministic bounded results; MCP tools keep their original identities;
policy-hidden tools never leak schemas. Activation is server-side
(`activate_discovered_tools`): it widens only the model-visible offer inside
the already-admitted executable set, never the policy or request authority,
and the loop reads the live contract so a discovered tool is genuinely
invocable. Skill activates installed SKILL.md skills owner-scoped through the
existing library with the shared approval/audit gate (`activation_eligible`),
loads bounded instructions and confined references, and treats skill content
as untrusted instructions — no permission changes, no automatic execution.
Focused tests cover discovery, activation, isolation, refusals, traversal,
protocol conversion and an end-to-end discovered-tool dispatch.

**Increment 6 status (verified):** real-provider acceptance ran the canonical
tool matrix through the actual Agent Core against TWO distinct wire protocols
(OpenAI Chat Completions and path-declared Anthropic Messages): `Write`
created real files on both, `Read` threaded real results into round-2
continuation, `ToolSearch` executed real inventory discovery on both, and the
designed negative paths (strict argument validation, request-authority
confinement, exact-approval after tool-result context) refused without
executing. Live acceptance found and fixed four integration defects (canonical
Write fence line-form, silently-dropped prompt sections, discovery-control
authority grants, RAG index coverage) and closed the advertised-but-unenforced
argument-bound gap. The denylist normalization now has ONE documented boundary
(`policy_spellings`): handler-id and canonical spellings deny identically at
every gate; MCP names never translate. Full redacted matrix:
`docs/architecture/M5_2_REAL_PROVIDER_ACCEPTANCE.md`. The exit gate remains
BLOCKED on independent second-provider credentials.

**Increment 7 status (verified): M5.2 exit gate PASSED.** The remaining live
gaps closed with real execution on both wire protocols: attended exact-approval
executed the sealed `Edit` and sealed structured `apply_patch` operations
exactly once each through the normal sealed-replay path (real replacements
verified on disk); `Glob`/`Grep` positive live executions returned real
filenames and content matches; the complete ToolSearch → activation →
invocation → result flow ran in one turn. The last defect — canonical-name
prescriptions ("call the Glob tool") deriving no grants — was fixed as the
allow-side counterpart of the denylist boundary. Independent-provider
acceptance is explicitly M5.4 scope. M5.2 is complete and published.

**Exit gate:** real provider-backed read/search/edit/patch/shell tests;
unread/stale file edits rejected; exact tool calls, permissions and
results agree between the model trace, Gateway and client UI. Verify
the **same canonical tool names and behavior** on at least two
different provider API protocols, with only wire-format translation.
No provider-specific renaming, duplicated tool catalog, silent tool
emulation or loss of results, authorization or streaming fidelity.

#### M5.3 — Natural CWD, permission UX and opt-in YOLO

**Increment 1 status (verified): natural CWD and persistent session
directories.** `src/session_cwd.py` is the single documented resolution and
validation contract: local CLI/TUI sessions start in the invoking shell's
`pwd` (validated; unusable `pwd` falls back to the execution HOME); Web and
future Telegram/remote surfaces default to the execution account's HOME; the
filesystem root is never selected; a per-conversation workspace remains
optional and is never mandatory. A selected CWD is validated server-side
(real directory, not sensitive, not deny-listed, not a root), persisted on
the shared session row, returned to the client, and shared by every
authorized client of the session; an invalid selection is refused with an
actionable reason and keeps the previous value. First-bind persistence stores
an authorized explicit bind as the session CWD (no silent relocation after).
CWD is not the sandbox: binding changes only where relative paths resolve and
subprocesses run — admission, policy, authority grants, vetting, deny lists,
resource confinement, read-before-edit and artifact publication are unchanged;
an exact-operation approval sealed for one workspace cannot execute against
another. The Web picker saves against the revision it opened with, even
when a focus refresh already displays a newer CLI edit in the toolbar.
Late folder results cannot replace a newer selection. Evidence includes the
CWD contract, session persistence and security tests plus the installed
CLI and desktop/mobile Chromium workspace checks. Setting a directory
from the CLI now requires a nonblank value and a saved directory in the
receipt; only `--clear-cwd` clears it. The terminal UI opens the active
conversation's saved directory with **F3**, using only the exact
Gateway read. Neither terminal client treats this metadata as proof of
local access or additional permission.

**Increment 2 status (verified): Hermes-style approval decisions.** The
Gateway approval system now answers every gated action with four consistent
decisions — Allow once (`allow_once`, executes the sealed action exactly once
and re-arms), Allow for this chat session (existing `approve`), Always allow
this specific rule (`always_allow`, executes now and persists a narrow,
revocable rule binding the exact reviewed operation — same tool identity
through the normalization boundary, same input, same effective directory,
same capability fingerprint), and Deny (default; timeouts, malformed
decisions, disconnected channels and unauthorized responders all fail closed
to denial). A scoped rule suppresses ONLY the automatic prompt for the exact
operation; admission, policy, request authority, resource/CWD binding,
sealed validation and replay checks still apply to every execution. No
wildcard or executable-prefix rules exist in this store. Web cards render
the server-provided options; CLI/TUI submit the same wire values; rules are
inspectable and revocable via the Gateway v1 API. Evidence:
`tests/test_approval_decisions_rules.py` (24 deterministic tests) plus every
existing approval suite (198+42 passed).

**Increment 3 status (verified): deterministic command-risk classifier.**
`src/command_risk.py` is one shared, Gateway-owned, local, deterministic risk
boundary for shell/process execution, running inside the existing approval
gate immediately before the four-decision flow and process launch (covering
Web/CLI/TUI/MCP continuations/background jobs — not one tool spelling). A
structured result (category, level, reason, matched segment, resource scope,
analysis completeness, version) maps LOW_RISK to "no additional risk prompt"
(all other gates intact), REQUIRES_APPROVAL to the existing four-decision flow
with the concrete risk reason, and DENIED to non-delegable refusal. Parsing is
quote-aware with conservative fallbacks: substitutions, heredocs, script
files, inline interpreter code, unknown executables and unbalanced quoting
never classify as safe; pipelines are data-flow expressions (download-and-
execute detection); wrappers recurse; safe inspection is differentiated from
mutation; sensitive paths gate reading AND mutation. The risk gate is
independent of the task/session bypasses; scoped rules keep their exact
operation semantics; delegated credentials keep their non-delegable boundary.
No YOLO, no LLM reviewer, no new permission engine. Evidence:
`tests/test_command_risk_classifier.py` (68 deterministic tests) plus every
gate/approval suite (190+) and the subprocess/background suites (102+).

**Increment 4 status (verified): secure opt-in YOLO mode.** Server-owned,
owner-scoped, session-scoped, revision-fenced state (`sessions.yolo_enabled`,
default OFF, idempotent migration) toggled ONLY by an authenticated user
action with an explicit confirmation (never model text, never an environment
variable, never inherited by new sessions). It suppresses ONLY discretionary
prompts — the risk classifier's REQUIRES_APPROVAL and the external-untrusted-
context gate for understood tools — while delegated boundaries, tool-policy
denials, DENIED risk classifications, request authority, confinement,
read-before-edit, artifact publication, unknown-tool fail-closed refusals,
auditing, cancellation and replay stay fully enforced. The classifier still
classifies everything when YOLO is on (truthful audit); saved rules keep
their narrow semantics; a YOLO operation never creates a permanent rule.
Wired from the admitted session only (protected server-owned field). Web:
`/yolo` command with a confirmation dialog + a persistent visible indicator
synchronized from server state; CLI/TUI: the same API/semantics. Evidence:
`tests/test_yolo_mode.py` (13 deterministic tests) plus the session/gate/
approval suites.

**Increment 5 status (verified): Agent-first experience and Chat/Agent
unification.** One interactive execution path: the legacy `mode` wire value is
accepted for compatibility and normalized once
(`resolve_unified_chat_mode` in src/gateway_execution_policy.py) — an
agent-permitted caller always runs the agent-first loop; a demoted caller
(`can_use_agent=false`) keeps the text-only ceiling (the plain-chat
compatibility adapter with `tools=None`, documented and audited in the route
source). The composer's visible Chat/Agent toggle, the tool-error mode
auto-switch, and the set_mode tool-hiding are removed (server authorization —
policy, privileges, request authority — governs tools, never a label); all
other composer/session features retained. The strict text-profile cutover
route is evaluated against the RAW legacy value and keeps its guarantees.
Historical sessions/transcripts stay readable without migration; the
`turn_mode` event contract remains. Evidence:
`tests/test_agent_first_unification.py` (12 deterministic tests) plus the
strict-cutover (71), policy, TUI/Gateway-execution, and frontend Node suites.
Contract: `docs/architecture/AGENT_FIRST_CONTRACT.md`.

**M5.3 status: COMPLETE — exit gate PASSED (verified).** Formal acceptance:
`docs/architecture/M5_3_ACCEPTANCE.md`. All ten binding requirements validated
with real Gateway execution evidence: natural CWD defaults (CLI/TUI pwd,
Web/Telegram/remote HOME, no implicit root/workspace), the persistent
session-scoped directory shared across clients, the four approval decisions
with genuine pending prompts and exactly-once sealed replay (real filesystem
evidence), the deterministic local risk classifier integrated at the shared
gate, secure opt-in YOLO (default OFF, confirmed enable, revision fencing,
audited suppression, all negatives intact), the unified Agent-first
experience with the legacy Chat compatibility boundary (the demoted caller's
text-only ceiling and the strict text-profile route preserved), and the
security-negative matrix (cross-owner, stale/replayed approvals, policy
denials, context-equality resume). 658 focused tests green.

**Post-release M5.3 regression correction (2026-11-11):** The first active
v0.19.0 Web deployment exposed gaps missing from the original English-only
acceptance fixtures: colloquial PT-BR local directory requests and trusted
confirmations lost read-tool admission; a Web-search toggle triggered unrelated
pre-search; the durable Web approval projection accepted only three legacy
decisions despite the five supported wire values; and a model could describe
unverified directory contents after every local inspection failed.

The corrective implementation admits only the relevant read tools for directory
listing (not general Bash), supports narrowly scoped copy/retry follow-ups,
unifies durable decision values, keeps exact-rule persistence after Web
settlement, and records actual blocked/executed tool evidence. Focused evidence:
130 authorization/approval tests, 259 Web tests, and 28 isolated PostgreSQL 17
turn-record tests, all green. This is a **hotfix**, not a new milestone or a
relaxation of request authority. Hosted release and production re-verification
are separate gates; document their actual results before calling them complete.

**M5.3 follow-up — risk-first default permission policy (local increment):**
the existing unified tool gate now allows confidently read-only native tools and
concrete LOW_RISK shell inspections without redundant prompts, even after
untrusted Web content. Normal mode prompts for writes, edits, deletions,
arbitrary execution and unknown effects; YOLO suppresses ordinary approvals
for authorized known tools, including destructive ones. The command-risk
classifier now treats mutating Git/Docker subcommands and filesystem creation
as requiring approval, not read-only. All tool-policy, owner, request-authority,
filesystem confinement, read-before-edit and replay gates remain mandatory.
This is distinct from unresolved natural-language follow-up intent routing;
a safe action without request authority is still refused. Contract:
`docs/architecture/M5_3_PERMISSION_MODES.md`. Local tests and commits are not
hosted publication or production acceptance.

**M5.3 follow-up — native tools / approval continuation (local corrective increment):**
Web Search and Shell are core Agent catalog capabilities, not chat composer
opt-ins. The admitted Gateway owns availability and exact grants, preserves
server denials, prevents unsolicited public pre-search, and retains the
approved tool inventory across a sealed approval continuation. The Agent Loop
no longer replaces a native catalog route with a Web-only schema surface;
ToolSearch provides on-demand authorized discovery without stuffing every
schema into every model request. Legacy text-only and external callers retain
their restricted compatibility ceilings. Contract:
`docs/architecture/NATIVE_TOOL_CATALOG.md`. Hosted CI, semantic-release,
production deployment and live authenticated acceptance remain separate gates.

- No mandatory per-chat workspace. Local CLI/TUI begin in the invoking
  shell's current directory; local Web and Telegram begin in the
  configured execution account's home. Remote CLI/TUI use the server's
  explicitly selected CWD, otherwise its configured/home fallback.
  A chosen per-session CWD persists and is consistently honored by file
  tools, shell, processes, agent context and approvals. Never infer a
  remote user's local filesystem or run as root implicitly.
- Provide the familiar Hermes-style choices: **allow once**, **allow for
  this session**, **always allow this specific scoped rule**, or **deny**.
  Centralize rules, provenance, expiry and revocation at the Gateway.
  Make a deterministic local command-risk classifier the default;
  optional smaller-model review requires explicit configuration, never
  a mandatory paid/external LLM. Detect destructive commands without
  trusting superficial string matching or treating a prefix like `rm`
  as an unlimited grant.
- Offer explicit, visible, opt-in YOLO mode per authorized profile/session,
  with a clear effective policy across all clients. YOLO may suppress
  ordinary user prompts but must **not** disable authentication,
  cross-owner isolation, OS boundaries, sandboxing or non-delegable
  privileges. Preserve exact-operation accounting and audit.
- Keep a unified **Agent-first** experience; remove the confusing
  Chat/Agent UI split once feature parity and migration are verified.
  Preserve legacy `mode=chat` API compatibility until clients migrate.

**Exit gate:** home/CWD fallback and session persistence verified in
local and remote transports; actual risky-command prompts and all four
decisions tested, plus explicit YOLO/deny/owner-boundary negative tests.

#### M5.4 — Model providers, metadata, reasoning and credentials

**Increment 1 status (verified): provider contracts, protocol compatibility
and credential isolation.** The provider-contract foundation is documented and
audit-verified in `docs/architecture/M5_4_PROVIDER_CONTRACTS.md`: one
provider-independent contract inside the Agent Core/Gateway (14 detected
provider identities; Chat Completions / Anthropic Messages / Ollama native /
Responses / Copilot adapters; the explicit `/v1/messages` path declaration
selects wire format only); truthful capability negotiation
(`model_tool_modes` per model; unknown stays unknown); server-owned
credentials with fingerprint-only exposure (audited: no key material in logs,
exceptions, SSE frames or API responses); credential changes cannot redirect
sealed operations. Live two-protocol acceptance carries over from M5.2's
harness; a second INDEPENDENT provider remains gated on authorized
credentials.

**Increment 2 status (verified): account pools, health, cooldowns and safe
fallback.** `src/provider_accounts.py` is the ONE Gateway-owned account-
selection contract: deterministic, explainable selection over owner-authorized
accounts (preferred → priority → health → caller order; never random
rotation); account keys = URL + credential fingerprint so same-URL accounts
cool independently; provider-aware error classification (429 quota-exhaustion
vs throttling, Retry-After delta/HTTP-date bounded, 401/403 DISABLE the
account instead of cycling credentials, 5xx/overload bounded cooldowns);
health states (healthy/degraded/cooling/unavailable/disabled) with sanitized
projections (`GET /api/v1/provider-accounts` and `mnerys models health`
share authenticated account-lifetime observations, with opaque IDs and no
extra provider calls). The signed-in **Provider activity** card in **AI
Defaults** shows the same opaque ID, status and cooldown as the installed
CLI, verified with a native Gateway, a local provider fixture and desktop
and phone-viewport Chromium. These are worker-local observations, not a
provider health check or account-wide usage report. The fallback chains re-order health-first with the primary never moved and the
candidate set never changed; side-effect safety preserved (pre-content-only
failover, durable tool receipts authoritative, bounded retries, immediate
cancellation). Rotation and fallback remain distinct operations. Evidence:
`tests/test_provider_accounts.py` (22 deterministic tests) + the llm-core
fallback/concurrency suites (103). Limitations: in-memory health state
(restart resets cooldowns — advisory by design), per-account quota dimensions
land with the metadata cache.

**Increment 4 status (verified): native reasoning, effort controls and token
accounting.** `src/reasoning_contract.py` + the Anthropic continuity chain:
three real defects fixed (the streaming parser dropped thinking_delta/
signature_delta — every tool-use follow-up lost the opaque signatures
Anthropic requires back verbatim, 400ing the round; the payload builder never
applied the thinking/effort configuration; the assistant history never
carried the blocks). Now: the per-generation config (adaptive+effort on 4.6+,
manual budgets with the documented bounds on 4.5-and-earlier, effort composes
with a budget only on Opus 4.5), verbatim thinking-block round trips (never
parsed/reordered/regenerated), session-level effort preferences (validated,
server-owned, protected from model text, surviving model switches), effort
levels for non-ChatGPT models from the verified models.dev reasoning_options,
and the accounting rules (no reasoning double-count, no cache double-charge,
missing usage stays unknown). Evidence:
`tests/test_native_reasoning_contract.py` (14) + the full affected round
(1213 green). Contract: `docs/architecture/NATIVE_REASONING.md`.

**Increment 5 (focused integration): account-global reasoning preference and
cross-client parity.** A single owner-scoped Gateway API exposes Auto, Off,
Low, Medium, High and Max to Web (composer), CLI and TUI, with the same
selection applied when Chat, Utility or Research requests use a supported
model. Provider adapters translate only documented model-supported levels;
unsupported values are omitted rather than guessed. Account preferences
override legacy per-session effort unless set to Auto, and endpoint renaming
updates its label in place without replacing credentials or model bindings.
New isolated unit/JS tests cover ownership, mapping, three transports, model
role dispatch and composer placement; these focused checks do NOT replace the
full CI or the M5.4 two-provider acceptance exit gate.

**Increment 6 (focused integration): dynamic context and output limits.**
The owner-admitted Gateway session projects the selected endpoint/model's
reported context and maximum output tokens independently, with their
source labels (user override, provider, cached models.dev, built-in estimate
or unknown). A bounded authenticated /models metadata read uses only a
registered, owner-visible endpoint; it never sends credentials to a
caller-provided URL, follows redirects or performs model inference. Values
are cached by owner, endpoint, credential fingerprint and model.
Web Chat Context refreshes on session/model changes, separates provider
maximum from configured generation allowance and never labels missing
metadata `No limit`. The API and TUI consume the same owner-scoped
Gateway session contract; `mnerys limits --session ID` provides CLI parity.
Stored output allowances are bounded to the selected model's known output
maximum at generation time; unknown maximums retain a clearly unverified
manual range. Focused tests cover per-model changes, ownership, sources,
limits and no regressions in model-context/generation budgeting. Web
rejects a calculation if the saved route changes during the metadata
read. CLI and TUI reject another session's limits and project only the
public fields; the installed CLI and signed-in Web were compared on the
same synthetic Gateway route. The installed CLI catalog keeps two
endpoints for the same model distinct, refuses duplicate routes, and
prints only public inventory metadata. The keyboard TUI highlights the
exact saved endpoint and does not write when it is selected again. If
it is no longer listed, the user must explicitly select a replacement.
Live provider acceptance and full CI remain open gates.

- Support validated provider adapters and account configurations:
  authorized Codex/ChatGPT subscription OAuth when terms allow,
  official Claude Code CLI/login integration only through permitted
  flows, NVIDIA NIM, FreeInference, OpenAI-compatible endpoints,
  generic API keys, local endpoints and other supported providers.
  A subscription must never be assumed equivalent to paid API quota.
- Support multiple profiles/accounts/keys, health, per-account quotas,
  rate limits, cooldown, key rotation, safe provider fallback and
  request-side-effect discipline. Key rotation and provider fallback
  are distinct; never retry a side-effecting operation blindly.
- Resolve actual context window, max output, token pricing and cache/
  reasoning capabilities from authoritative provider metadata when
  available; use a maintained catalog such as models.dev as a fallback,
  with TTL/ETag caching, provenance, refresh and per-model user overrides.
  Unknown price/limits remain **unknown**, never invented or assumed free.
- Support provider-native thinking/reasoning fields, effort options,
  opaque signatures, streaming deltas, token accounting, cache reads/
  writes and round-trip serialization without dropping provider state.
  Evaluate stable libraries/SDKs against actual versions before
  introducing adapters or dependencies. Preserve raw reasoning privacy
  and compatibility constraints.

**Exit gate:** versioned provider contract tests, two real providers
and local-compatible fallback where available; audited credential
isolation, model metadata/override behavior, reasoning and cache usage.

#### M5.5 — MCP, skills, hot reload and verified learning

**Local implementation verified; milestone still open.** The MCP catalog
can refresh from a live stdio, SSE or Streamable HTTP connection without
reconnecting. An isolated Web-route test uses the real admin guard with
fixture credentials and a loopback Streamable HTTP server to add, refresh,
disable, re-enable and remove a configuration. Changing the catalog does
not reconnect the live transport. Disabled tools stay visible in the admin
inventory but remain excluded from offered schemas. Prior projections stay
detached and stale tool bindings cannot execute against the changed catalog.
Turn prompt prose now emits MCP headings only for connections with an
admitted tool. The catalog groups identical display names by connection
identity; a selected tool does not inherit an unrelated connection's
heading. Inert metadata tests cover catalog removal and re-addition
without rewriting the previously returned prompt text. This does not
grant tool execution or verify provider cache behavior.
A separate native-app test signs in through Web authentication, keeps an
installed CLI attached to the same conversation, and updates a loopback
MCP catalog on the existing connection. The admin routes expose no tools
during the refresh, retain the disabled choice afterward, and preserve
the exact conversation and its revision-checked Web edit through disable,
re-enable and removal. The CLI reads that same persisted conversation
but its chat token cannot read the admin catalog. The fixture advertises
inert metadata only; it does not establish provider cache or live tool
execution behavior.
Skills now preserve origin, tie audit
results to the tested revision, and support owner-only Markdown history and
draft restore through the local API and Web panel. The Web preview
requires the exact listed revision before enabling Restore, and only
a confirmed draft for the selected skill is reported as restored. An
uncertain response requires reopening history before attempting again.
Desktop and mobile Chromium verified this against the local Skills API.
When the owner turns off\nautomatic skill approval, model-authored revisions remain drafts until the\nowner publishes them in Web Skills. Tool and delegated requests cannot\nsubstitute for that review, and teacher drafts stay outside the prompt\nindex. These checks do not
establish hosted rollout, cross-client learning acceptance, or provider-side
prompt-cache behavior. See [tool and skill contracts](architecture/M5_2_TOOL_REGISTRY.md).

- Provide installation/configuration/discovery/enable-disable for MCP
  servers and skills via the shared Gateway, with owner-scoped
  permissions, explicit consent and command/slash-command integration.
- Support hot reload with versioned catalog snapshots: new turns can
  use updated capabilities without restarting the whole Gateway;
  in-flight turns retain the exact trusted schemas and permissions
  admitted at their start. Report when a refresh changes prompt-prefix
  caching or when a provider cannot defer tool loading.
- Support skill creation, extraction of reusable solutions, testing,
  provenance, inspection, versioning, rollback and opt-in publishing.
  Learning from conversations is not an unreviewed elevation of
  executable code or instructions; auto-learning must honor consent
  and treat external/skill content as untrusted.

**Exit gate:** live MCP/skill add-update-disable without lost sessions;
old-turn/new-turn snapshot security, cache behavior and tested skill
learning/revert flows.

#### M5.6 — Persistent agents, persona and memory

**Configuration and owner Gateway turn composition verified locally.**
`/api/v1/agent-profiles` stores private, owner-scoped profile documents and
a configured default. Replacing a saved profile requires its current
revision. `PUT /api/v1/agent-profile-default` changes or clears the default
without editing documents; it checks the previous selection to reject stale
writes. Delete a saved profile by supplying its current revision; deleting
the active default also clears its selection. This removes the saved
documents, not answers in conversation history or copies in prior backups.
Direct owner requests to `POST /api/v1/turns` use the default when
`profile_id` is omitted, choose another profile by ID, or opt out for one
turn with `null`. Web requests must explicitly name a profile or ask
for the default with `use_default_profile`; legacy, group and utility
callers that omit both fields do not receive private profile documents.
Profile documents are not added to incognito, approval, internal or
specialized research, comparison, image, and native notes turns. A turn
with profile documents stays on the selected model route; it won't send
those documents to another endpoint on automatic foreground fallback.
Delegated tokens cannot manage or directly supply private profile context. Profile documents are bounded reference data for
the session's configured model, not a permission grant, a model setting,
or entries in history or its compaction input. Model answers are ordinary
conversation content: they may reflect documents and are visible to clients
already authorized to read the conversation. Only include material appropriate
to send to the selected model and expose through its answers. The Web
composer exposes **More tools → Private profiles** for create, edit, default
and delete, plus a per-chat override in the open tab. Changes to a saved
profile or the account default are server-side; the per-chat override is
not retained on reload. Verified locally on desktop and mobile against the
Gateway API. The editor now keeps the draft if the save response does not
confirm the exact profile, content and new revision. Desktop and mobile
Chromium verified a write that committed before its response was changed;
the browser reported it as unconfirmed without retrying. Local profile memory management is owner-only and separate
from persona documents and the account memory bank. The Web profile editor
exposes these controls under **Local memory**, including a local JSON
download and destination-confirmed restore. The Web view now requires
the selected profile's exact bank before rendering or preparing a
download. An unconfirmed consent or retention write clears the bank
view without overwriting the draft or retrying the write. The scoped API supports
explicit opt-in/out, saving a memory, exporting the bank, and forgetting
a memory. An exported bank can be restored into an explicitly
chosen enabled profile; a conflicting record ID aborts the entire import.
Owners can retain entries indefinitely (default) or set a private bank's
maximum age (1–3650 days). Expired entries are discarded when the bank is
used for recall, export, or writing entries; inactive banks are not swept
on a timer. Loosening a policy does not revive expired entries and backups
do not change retention. Restore rejects backups with future timestamps or
entries outside the destination's limit rather than silently dropping them.
Opting out preserves unexpired records for export or deletion; forget saved
memories before deleting the profile. The bank is recalled locally for
relevant, owner-admitted Web/Gateway chat
when enabled. Per-session and request memory opt-outs still apply. Profiled
turns do not recall account or legacy persona memory or send the response
to automatic naming or extraction. Saved memories are not added by the
assistant automatically. Newly saved profiled chats retain a lineage
marker in their transcript: automation does not learn from later replies
in that lineage, generate model-based titles, or send it to a utility
model for summarization. Context trimming still works without a summary
model; a fork that includes the marked history keeps this boundary.
This cannot identify profile-derived text saved before the marker or
manually copied into another chat. In the local native acceptance test,
the profile, its opt-in setting and its memory survived an application
restart and an archive restore into a separate data directory. A
chat-scoped token could not read either private endpoint, and a Web turn
that did not select the profile sent neither private document nor memory
to the simulated provider. Opting out and forgetting the restored memory
did not change the original directory. Broader cross-client parity and
a live Hindsight integration remain open. Private profiles do not replace
legacy presets or create separate capabilities.

- Store a persistent default agent/persona in user configuration rather
  than requiring per-chat persona files. Support multiple selectable
  agents with editable `SOUL.md`, `USER.md`, `MEMORY.md`,
  `AGENTS.md` and optional identity/config files, with documented
  scopes, precedence, migration and safe updates. Context files
  inform behavior but **cannot** grant execution authority.
- Offer local lightweight memory by default and optional Hindsight
  self-hosted/cloud through an isolated retain/recall adapter. Keep
  memory database distinct from context/persona files. Support explicit
  consent, user/agent isolation, retention, forgetting, export, backup,
  migration without loss and cache-compatible context assembly.

**Exit gate:** agent/profile changes persist across restart and devices,
owner isolation and migration tests pass, and memory opt-in/out,
deletion/export and restore are verified.

#### M5.7 — Telegram as a first-class Gateway client

The first transport boundary validates Telegram's webhook secret, numeric
sender, chat, and exact topic against a server-owned link. Text and
callback data are separated; admission is not proof of an approved tool
decision. Synthetic protocol fixtures exercise unknown senders, groups,
private topics, inaccessible callback messages, and bad authentication.
Private one-to-one enrollment uses the authorized browser session and a
short-lived Telegram deep-link code. Only the same browser owner/session
can confirm the code returned in the verified private chat. Codes are
hashed, claims are consumed once, and a link is rejected if its stored
session incarnation no longer matches. This was tested against a
disposable SQLite database, including a concurrent claim and restart.
Private text dispatch uses the same persisted Gateway composer as CLI.
A Telegram update reserves one durable turn; retries return its state
without rerunning it or interrupting an active local turn. A native Gateway
test restarts the process and opens the same Telegram-origin turn in a
signed-in Web page and installed CLI and TUI. An exact original-message
`/turnstatus` confirms the saved delivery after restart, without invoking
the model or resending the answer. The test uses disposable SQLite and
loopback Bot API and model fixtures, not live services. An owner-archived
conversation stays paused across restart. Restoring it through Web
recovers the original delivery status without invoking the model again.
If shared model policy or the message allowance refuses a new turn,
a currently linked private chat receives only the matching recovery
guidance. The resolved update is recorded before sending; an uncertain
acknowledgement is not retried. This was checked with a simulated Bot API.
A second native fixture accepts a UTF-8 text document and uses one
local model turn, then recovers the caption and reply after restart.
Web retains the attachment reference; CLI history returns visible
text, not attachment metadata. The installed TUI and Telegram status
recover the same reply and delivery state. An unsupported PDF is
refused without downloading it or starting a turn. A third fixture holds
the simulated model response while the installed CLI cancels the exact
active Telegram-origin turn. After restarting Gateway, Web and CLI show
the same cancellation; the original-message Telegram status confirms it
without a model replay or an unsolicited reply. This does not add a
Telegram cancellation command or prove the absence of external effects.
A standalone `/cancel` is ignored instead of being sent to the model,
even if the incoming update omits its command entity. A malformed
private `/status` control is also kept out of chat without starting a
turn; valid private status and mentions in ordinary text are unchanged.
The [first live private-text pilot](architecture/TELEGRAM_CLIENT.md#first-live-private-text-pilot)
is defined but has not been run.
In the same fixture, an ordinary CLI chat token cannot revoke the link. After the
signed-in Web owner revokes it, the poller consumes a status request and a
new message without replying, calling the model, or changing saved history.
After revocation and Gateway restart, pairing the same Telegram chat
again does not expose a receipt from the old link. Web and CLI still
read the original saved turn, and Telegram reports delivery for a new
turn started on the new link. The native check uses simulated services.
No callback
authority or private profile documents are granted. The native Bot API
adapter sends only committed final text, and stores durable message
receipts per part. A lost acknowledgement stays unknown instead of
triggering a blind resend. The verified reply route commits with the
turn itself and can be restored without storing the incoming prompt,
update payload, bot token, or raw API response. Round-trip delivery,
duplicates and restart were verified with a synthetic Bot API transport
and disposable SQLite and PostgreSQL 17, not a live bot. Native long polling can receive
updates without a public inbound endpoint. One tested poll cycle saves
the handled prefix as a SQL cursor and does not acknowledge a message
that is still blocked by a busy session. It does not remove configured
webhooks. A separate bounded delivery pass recovers completed replies
from SQLite after restart and does not export running or pending-approval
contents. The [opt-in connector](architecture/TELEGRAM_CLIENT.md) runs
these loops only after schema, bot identity and transport checks. The
connector rejects concurrent startup on the same instance before those
checks finish, keeping readiness unavailable until verified. A stopped
instance can restart; this is not multi-process coordination. Transient
read-only Bot API startup checks receive bounded retries with backoff.
Definitive identity, authorization or webhook rejection leaves polling
off. Readiness remains unset until both transport checks are confirmed.
Across native process restarts, disabled or multiple-worker configuration
made no Bot API calls; a configured webhook was detected without being
altered. A verified polling configuration then exposed the owner's
empty link inventory. This used a synthetic Bot API and one native
process per boot, not real worker coordination. Owner
HTTP endpoints and the Web composer support same-origin enrollment
and revocation, tested in the desktop and mobile browser. Active turns
send Telegram's native typing indicator without exporting draft text
or tool events. A native Gateway held a simulated model response and
confirmed that the linked chat received only the typing action while
running, then one final reply and no further typing while still linked.
Web and the installed CLI saw the same saved result. This did not use
a live bot or model. A separately opted-in Notes review can be transferred
from the browser to one private Telegram chat, then approved once or
denied through the original durable Gateway fence. An in-process ASGI test
uses native login and session middleware to verify that transfer requires
a signed-in same-origin request and that both decisions persist in SQLite
through a synthetic Bot API callback. A separate native Gateway process
test confirms both decisions over the simulated Bot API. After restart
the poll cursor resumes and the same review button cannot apply the
decision again. At the saved card's exact expiry, a fresh button click
also fails after restart without recording a decision or starting the
operation. The Notes operation is inert. Notes contents and results
stay in Mnerys. Linked private chats now accept bounded UTF-8
`.txt`/`.md` documents as owner-scoped attachments with tools disabled.
An individual Telegram photo or a PNG/JPEG sent as a file uses the
same private upload pipeline and exact vision-capable route as CLI.
A native process test follows one selected, normalized Telegram photo
through the loopback model. After Gateway restart, signed-in Web keeps
the same photo reference and installed CLI and TUI read the same saved
turn. Telegram reports its original delivery without another download,
model call, or answer. The Bot API, model, and cached vision capability
in this test are simulated.
Only one bounded variant is downloaded, with a byte cap even when the
size is not supplied. Album members are not accepted as separate
photos or documents: the poller consumes them without fetching files
or starting any turn. Standalone messages and attachments still work. Archiving a conversation pauses its Telegram link without deleting it. SQLite and PostgreSQL 17 synthetic Bot API round trips verify no new prompt or download during archive, and focused fixtures verify that a pending reply seen by the worker while archived is not sent or replayed after restore. Broader
approval surfaces, other file formats, voice, streaming edits, group links
and live acceptance remain open. Keep turn and reply receipts at least as long as the
24-hour Telegram update window. The active-turn
guard is in-process; a multi-worker deployment needs a shared session
writer fence before enabling this connector.

The native `/status` command reports the exact paired link as active or
paused by archiving without exposing conversation metadata or starting a
turn. `/help` in the same verified private chat describes the existing
status controls, or tells the owner to restore an archived conversation.
Synthetic Bot API fixtures cover both states and at-most-once replies.
Signed-in Web and authenticated CLI can reopen an exact saved turn. In an
active private Telegram link, replying to the sender's original recent
message with `/turnstatus` reads only its saved state; it does not expose
internal IDs, watch activity, or repeat work. A temporary database error
now gives a sanitized unavailable result, distinct from a missing turn,
only if the private link is still current. Disposable SQLite and
PostgreSQL 17 regressions verify recovery on a new explicit command
without resending or replaying the original turn. An authenticated
unlink atomically invalidates pending confirmations scoped to that
owner and linked chat. In an isolated native restart, a new pairing was
required and the old confirmation was refused. Legacy Telegram messages
without an origin ID cannot be looked up by this command. A completed turn alone
does not prove Telegram received the reply. For that exact linked turn,
the command distinguishes a Bot API acknowledgment for all saved reply
parts, a definitive failure to send the full reply, and an unconfirmed
delivery. If sending failed, read the saved answer in Mnerys. An
acknowledgment does not prove a person received or read the reply.
In native restart tests, a simulated lost Bot API acknowledgement stays
unconfirmed, while an explicit rejection stays failed. Telegram reports
each exact delivery state after restart, and Web and CLI still show the
completed answer. Neither case resends the reply or reruns the model.
For a multipart reply, the native test loses acknowledgement of a
middle part after the first was accepted. The first receipt stays
confirmed; Telegram neither repeats it nor attempts the tail after
restart. Web and CLI keep the full saved answer. The worker also
rechecks Mnerys' delivery window immediately before each part. If the
window expires during delivery, it preserves confirmed parts without
sending or replaying the remainder. Scheduled notification history
is owner-scoped in Web/CLI/TUI; Telegram push delivery is not implemented. Conversation pairing is
not permission to export account-wide notifications or private turn links.
See [scheduled notification behavior and limits](architecture/TELEGRAM_CLIENT.md#scheduled-notifications).

- Use the **same** Agent Core, session contracts, personas, models,
  permissions and tool results as Web/CLI/TUI. Telegram bot onboarding
  is optional; link numeric user identity and enforce allowlists,
  deny unknown users/groups, and isolate user/chat/thread state.
- Support commands, session selection, messages, edit/update, files,
  voice attachments where enabled, real streamed/progress messages,
  approval cards and decisions, cancellation, resumption and scheduled
  notifications without a Telegram-only agent implementation.

**Exit gate:** real owner-linked Telegram-to-Web/CLI conversation and
tool-approval continuity, denial, unknown-sender, group/thread
isolation and restart tests.

#### M5.8 — Onboarding and configuration lifecycle

The CLI can replace a named profile without sending an old credential to
the replacement endpoint. Optional `connect --verify` checks v1 model
discovery before saving; an unsuccessful check preserves the previous
profile. An explicit token source takes precedence over an inherited token;
empty standard input with the stdin option means no token. An installed
wheel verified these outcomes and rollback against a native loopback
Gateway. A missing, empty or malformed managed credential now stops
locally instead of quietly using an anonymous connection. An intentional
anonymous profile or explicit token override still works. Saved connection
selection uses an explicit profile, then
`MNERYS_PROFILE`, then the last connected profile. Two isolated native
Gateways confirmed that the installed CLI selects the intended catalog;
a missing selected profile makes no fallback request. These checks
verify Gateway access, not provider inference or the shared Web/CLI
onboarding exit gate. The Web `/setup` flow creates
an owner-only provider endpoint and never adds the credential to an
existing shared endpoint or makes a private model the server default.
Private setup requires a signed-in administrator. Explicit verification
does not accept a stale catalog or modify the existing credential after
a failed current model-list probe. The UI distinguishes listing models
from generating a reply. Gateway model discovery reads only enabled
endpoints shared with or owned by the authenticated caller; it makes no
provider requests. The Web checklist can explicitly list those same model
and route IDs as the installed CLI. It separates unavailable results from
an empty registration list and does not treat a listed route as proof of
working inference. Gateway v1 stores authenticated checklist progress by
account and exposes explicit resume, review, skip, restart and finish
operations. Checklist completion records user review, not verified
provider or permission readiness. The installed CLI and the optional
Web checklist (welcome screen or More tools) use this lifecycle.
A local Chromium desktop/mobile test shared real state with the CLI,
including a stale-write refusal. Web and CLI can review any outstanding
step; Web also confirms any reset before replacing shared marks and
rejects a reset if the other client updated them during confirmation.
A fresh authenticated install and a separate process loading the same
installation preserve checklist progress. Native desktop and mobile
Chromium and the installed CLI separately verified skip, resume, review
and finish with the same stored revisions across a restart. Opening the
checklist does not write progress; another signed-in account has its own
checklist. An installed CLI confirms a checklist write only when the
returned state, reviewed steps and revision match the requested change.
It does not retry an unconfirmed write. The Web model list times out
without retrying and leaves the refresh control available; an explicit
retry reads the Gateway inventory, not provider readiness. The keyboard
TUI opens the same read-only account checklist with **F2**, can refresh
without changing a review mark, and preserves the conversation draft.
An imported preferences section merges against the current account state
under the store lock instead of undoing unrelated edits from another client.
It does not import onboarding or another account's records. Invalid
preference records are refused without replacing them. Portable private
backup records restore into the current account, not the source owner.
Cross-account skills are restored as reviewable drafts. Reopening local
stores verifies owner isolation and deduplication. The Web backup
chooser presents categories and their scope before sending any file
data; cancel has no server effect. An uncertain import is not
automatically retried. Desktop and mobile-emulated Chromium also imported
the private subset of an authenticated export from a separate local
installation. Private data stayed with the destination owner after
restart; unrelated destination data was unchanged. This is not an
atomic multi-store restore.
A saved Default Chat endpoint is not silently replaced if it becomes
unavailable. The Web settings preserve the saved model/endpoint pair
and show that it is absent from the catalog; the Gateway does not send
that model to a different endpoint. Older settings without an explicit
endpoint retain their existing owner-scoped fallback. Concurrent
CLI processes save named profiles without erasing the other successful
write. An installed Linux CLI test
preserved both authenticated profiles; a reader racing credential
retirement fails closed and can be rerun against the current profile.
Windows uses its native byte lock but was not tested at runtime. The full
configuration and real provider acceptance gates remain open.

- Introduce incremental Web/CLI onboarding for user/agent identity,
  language, provider/model, credential mode, memory backend, tool
  permissions, optional Telegram and a real connection test.
- Allow reconfiguration without losing conversations, models or
  preferences. Defaults remain private, maintainable and free of
  mandatory paid services; secrets are never exposed in logs or Git.
- Include consistent UX for agent selection, tools, model capabilities,
  approval policy, YOLO status and failure/rollback explanations.

**Exit gate:** fresh and existing installs complete or skip onboarding;
settings remain stable across restart and backend changes.

#### M5.9 — Workflows, integrations and autonomy

The existing scheduler preserves the absolute instant of one-time
schedules with explicit offsets on creation and edit. Legacy timestamps
without an offset still mean UTC; this does not migrate old task rows.
Gateway v1 and the installed CLI expose recent owner-scoped workflow
status, runs and notification receipt metadata from the existing
scheduler. These reads do not trigger jobs or consume browser notices. The shared
next-run view does not expose a paused or completed workflow's saved
deadline as a scheduled execution. It leaves persistence untouched and
still reports active deadlines, including deferred event workflows.
The installed CLI can open an exact workflow's saved-run summaries in a
signed-in browser. Web and CLI show the same saved run IDs, statuses and
timestamps without exposing the prompt, result body or execution controls.
This publishes no workflow and does not resume one.
Web and CLI reminder lists distinguish the scheduled time from the
recorded in-app receipt time. The receipt must exist in the current
owner's history; an absent receipt is not inferred from the schedule.
The CLI refuses an oversized receipt page or one with missing or
duplicate IDs rather than printing partial history. The Web keeps one
notification read at a time and does not render late responses after
tracking ends. A recorded receipt is not proof that a browser displayed
it or that a person read it. Stopping the browser read does not undo
a server-side receipt.
The first bounded workflow is a one-time, in-app Web reminder. There is
no inference or external delivery. The native scheduler atomically
commits one run and receipt, handles replay and cancellation, and
expires a notice missed by more than 24 hours. Real SQLite/PostgreSQL 17
tests cover competing threads and independent processes, write failure
and restart. If a later receipt write fails, only earlier committed
receipts from the batch reach the in-app queue. The failed and later
reminders stay pending and can be processed without replaying the prefix. The real application startup delivers an overdue-but-still-
eligible notice with network disabled; the
browser renders the in-app toast without creating a second log row or
an operating-system notification. Installed CLI tests exercise
schedule, repeat, list, reschedule and cancel. Web supports the same
operations. The same revision-checked time change refuses stale or
delivered reminders and keeps the original creation key valid. Web and
the CLI's reviewed cancellation refuse a stale revision, including a
reschedule committed between the cancellation's read and write. Chromium
verified local-time conversion, deliberately lost create and edit replies,
retries without duplication, and a CLI reschedule followed by a rejected
stale Web cancellation and a successful cancellation after reloading.
Web and CLI can pause the same reminder and rearm it only at an explicitly
chosen future time on the reviewed paused revision. Paused reminders do
not deliver at their former time; a task already delivered cannot be
reopened. SQLite, PostgreSQL and Chromium tests cover replay, a competing
delivery and both directions of Web/CLI handoff. This is a bounded
one-time workflow, not a resumable agent run.
A successful action workflow delivers its result to the owner's pending
Web notifications when that output was explicitly enabled at admission
and remains enabled at completion. Its saved receipt remains readable
after consuming the notice; CLI/TUI receipt metadata omits the body.
SQLite and PostgreSQL 17 cover the queue and stored receipt. A separate
signed-in Chromium test uses a disposable native action and verifies
that the owner sees the result once as an in-app toast when system
notification permission is unavailable. A different owner sees nothing,
and the toast does not write another receipt; the installed CLI reads
the original metadata. Silent defaults remain unchanged. General workflow definitions,
longer resumable runs and Telegram notification delivery remain open. On
startup, an existing one-time workflow that began before a crash pauses
for review instead of silently repeating potentially completed effects;
a merely queued one remains eligible. The native scheduler also checks
the current owner after waiting and before dispatch. A retired owner
cannot start a queued workflow, and a changed task is not the same
authorized dispatch. The scheduler also claims the exact persisted
queued receipt before launch: missing, cancelled or foreign-task receipts
cannot start, and two waiters cannot claim the same receipt. Automatic
pollers use the same durable receipt for a given task and exact saved UTC
due instant. SQLite and PostgreSQL 17 tests hold the first run open while
another poller tries to launch it, and verify that a rescheduled occurrence
cannot start from an obsolete queue entry. Changing execution inputs after a
run is queued, or before the claimed run is started, invalidates the old
receipt without executing the new definition. If the same automatic
occurrence is still due, it is paused for review; a replacement schedule is
preserved. Name and bookkeeping edits do not invalidate the definition.
Explicit manual executions are still distinct. A new scheduler process leaves another worker's live
receipt alone. Each queued receipt and its expiring ownership are
stored together; the worker renews that ownership using the database
clock. An abandoned queued run never started and can be rescheduled.
An abandoned running occurrence has an unknown outcome: the receipt
becomes aborted, and an unchanged automatic schedule is paused for
review rather than silently firing again. An interactive Web owner can
request a stop for an exact run held by another live, control-aware worker.
The request is durable and appears as pending in the same Web and CLI
history; the owning worker checks its lease heartbeat and dispatch gates.
A pending request does not confirm that the run stopped, and no stop undoes
effects that already began. Paired read tokens cannot submit the request.
A native Gateway and a separate scheduler process sharing SQLite verified
pending and terminal history with the installed CLI using an inert action.
Workers without an exact live control record reject remote requests. Stop
the old scheduler before upgrading from a version that does not record
ownership. Skipped runs remain visible in the
workflow history. The bounded periodic recovery sweep handles expired
running receipts before abandoned queued ones. It uses database-clock
lease expiry to order each class and does not dispatch jobs. An isolated
backlog test verifies this ordering in SQLite and PostgreSQL 17.
If an inert manual run finishes after a concurrent pause or change to its
schedule, recovery of that terminal receipt does not overwrite the new
schedule. A deferred run also keeps a superseding pause or deadline
and records that it did not schedule a retry. Stopping an in-flight
manual run records the aborted receipt without moving a newer paused
deadline or clearing a replacement one-time occurrence. Local SQLite
and PostgreSQL 17 worker tests cover those cases and the unchanged
schedule. A failed run likewise records its error without undoing an
in-flight pause or advancing a replacement deadline. Startup deferral
now checks eligibility in the database update itself. A concurrent pause,
future deadline, or already tracked run is left alone. A still-overdue
active schedule continues to use the existing 60-second deferral. Both
SQLite and PostgreSQL 17 checked this with separate connections.

- Deliver shared workflow definitions, scheduled/conditional jobs,
  long-running resumable tasks, notifications, MCP-powered integrations
  and slash commands using the existing Gateway auth, admission and
  audit boundaries.
- Define state, idempotency, cancellation, backoff, receipts, missed-run
  behavior and side-effect recovery. Preserve user permissions; no
  silent provider spending or unbounded unattended actions.
- Keep integrations modular and optional, with secure credential
  management and backup/export for their configuration.

**Exit gate:** repeatable local/remote workflow and scheduled Telegram/
  Web notifications, denial/expiry/cancel/restart behavior and tested
  duplicate-effect prevention.

#### M5.10 — Integrated capability acceptance and closeout

[Local M5.5 acceptance](../tests/test_skill_native_revision_parity.py)
exercises the native Web API with two signed-in accounts and an installed
CLI attached to the same Gateway.
The non-owner cannot preview or restore a private skill revision. The
owner must use the current revision to restore it as a draft. After a
server restart, the restored draft remains outside the model-facing skill
index and both clients still read the same saved session settings they
support. The installed CLI's built-in tool names remain unchanged; its
chat token cannot read the owner's private skill history or Markdown,
including after restart. The installed CLI also reports an authoritative archive flag when the
Gateway supplies it. A native Web archive and restore verifies that
both clients read the same flag and revision; legacy absence remains
unknown. No skill or model
is run by this test.

Keep local acceptance separate from the remaining live gates. An
authenticated, persisted read does not prove provider inference, tool
execution, prompt-cache behavior, autonomous learning, or delivery on a
real Telegram bot. Run those gates in a dedicated authorized environment,
with actual receipts or state changes as evidence. Local successes do not
replace required CI, security scanning, or release verification.

- Validate real providers, native tools, approvals, YOLO, CWD, MCP,
  skills, agent identity, memory, onboarding, Telegram and workflows
  through the one Gateway, with safe default permissions and accurate
  client reporting.
- Validate desktop/mobile Web, CLI, TUI and Telegram according to
  their supported workflows. Use scoped tests during development and
  complete CI/security/release verification on the publication trigger.
- Update docs, website and release-facing feature states **only** after
  verified exit gates; explicitly label planned and preview-only work.

**M5 done when:** every M5.x exit gate passes, required first-class
capabilities operate through one authenticated Gateway, and no client
claims tool execution without a real authorized tool event.

**Tool contract references:** primary:
[Claude Code built-in tools](https://code.claude.com/docs/en/tools-reference),
[Anthropic tool-use contract](https://platform.claude.com/docs/en/agents-and-tools/tool-use/how-tool-use-works),
[Anthropic Bash tool](https://platform.claude.com/docs/en/agents-and-tools/tool-use/bash-tool),
and [Anthropic text editor](https://platform.claude.com/docs/en/agents-and-tools/tool-use/text-editor-tool).
Compatibility references:
[Hermes built-ins](https://hermes-agent.nousresearch.com/docs/reference/tools-reference),
[Gemini CLI tools](https://geminicli.com/docs/reference/tools/),
[OpenAI Codex tool guidance](https://developers.openai.com/cookbook/examples/gpt-5/codex_prompting_guide),
[OpenAI native apply_patch](https://developers.openai.com/api/docs/guides/tools-apply-patch),
[OpenClaw exec](https://docs.openclaw.ai/tools/exec), and
[MCP tool specification](https://modelcontextprotocol.io/specification/2025-11-25/server/tools).
Official version-specific documentation and runtime tests take priority
over static name lists and assumptions about what every model learned.

### M6 — Unified client experience and final parity

**Planned; this is the former M5, moved after the new M5 capability
foundation.** Capability-level parity is required throughout M5; M6
focuses on closing remaining UX and compatibility gaps rather than
building parallel engines.

**Web/CLI acceptance:** compare behavior under the same owner, session,
Gateway state and permission. Similar button or command names alone
do not establish parity. Do not give bearer tokens more authority just
to make the two clients look the same.

| Capability | Evidence and remaining scope |
| --- | --- |
| Setup checklist | Shared progress, skip/resume, and restart verified. A CLI change can supply the reviewed revision and is rejected after a newer Web change, leaving browser progress intact. Full configuration and provider testing are still separate. |
| Private Web reminders | Shared create/list/reschedule/pause/rearm/cancel and the same committed receipt. Web renders the notice; CLI can inspect its receipt metadata. Telegram delivery is not part of this proof. |
| Saved conversations | The installed CLI can explicitly start an empty conversation without sending a message or reusing the current one. An authenticated Web export reads the same new conversation and its registered model, and the CLI reads it after local archive restore. The installed CLI can also generate a signed-in Web link to an exact conversation. Chromium on the native app verified that a missing link or a disappeared history does not open a different conversation or send anything, and the user can explicitly start a new one afterward. The signed-in Web conversation also verifies the exact visible session before offering commands to read it or continue it in the installed CLI. Copying the history command makes no write and a missing session yields no command. CLI list/history read persisted Gateway data. List selection requires an exact ID when multiple conversations are visible. The list excludes cache-only, archived, internal and unclaimed records and fails closed if storage is unavailable. Web Library and its fallback restore through the same authenticated route and do not report refused or ambiguous receipts as successful. A native Chromium and installed CLI check verified that only genuinely restored conversations reappear in the CLI active list, including keyboard-only restore and Escape focus return in the fallback Library. An archived conversation refuses new Web or CLI chat input until restored; this does not cancel an already-running turn. A real archive or restore advances the Web/CLI session revision once; a duplicate action does not advance it again. An installed CLI test verifies a stale review is rejected after the Web round trip and a freshly reviewed edit still works. The installed CLI can list archived conversations, archive or restore by exact ID, and read the same archive state in Web. Native tests cover unchanged transcripts, repeat idempotence, stale revision refusal and rejection across accounts. Desktop and phone-emulated Chromium verify the same saved workspace and confirmed archive restore against the installed CLI. These are touch-viewport tests, not physical-device certification. The keyboard-operated TUI also lists, archives and restores using the same Gateway receipt as the CLI. Web Archive opens the confirmed history with the composer disabled; a delayed preview cannot replace a newer selected conversation. Both the primary Archive library and the fallback are exercised in Chromium. An installed CLI link also opens the exact eligible archived history read-only without restoring it; owner and visibility checks still apply. Its live SQLite Gateway test preserves history, disables new input until restore, and leaves an already-running turn alone until explicitly cancelled. SQLite failure tests and a native PostgreSQL 17 restore cover those boundaries. The installed CLI JSON export and Web downloads reuse one persisted transcript and exclude hidden turns, system or tool records and raw attachments. Signed-in Web name and reasoning edits and noninteractive CLI edits share revision-checked storage; authenticated application and installed CLI tests cover rejection without partial changes. The Web model picker updates only after server confirmation, and existing-tab sends no longer reapply a cached route over a CLI change. Signed-in registered Web choices now use the same revision-checked write as the CLI and honor the Web's configured model inventory without requiring provider reachability. Registered choices use the same saved inventory on both surfaces. Only the CLI can probe a never-configured endpoint to bootstrap; unauthenticated/local legacy writes remain separate. |
| Saved message search | The installed CLI, Web search and keyboard-driven TUI use the same bounded projection of visible text for the current owner. Active conversations are the default; authenticated users can choose archive-only scope explicitly. Web and TUI open archived matches as read-only previews. Textual pilot coverage verifies exact result selection and prevents a restored conversation from becoming editable in the already-open preview. Unclaimed and internal conversations and hidden messages do not contribute results. Search returns a snippet and exact ID, not surrounding context, and performs no model call. Native Chromium verified a delayed older search cannot overwrite the current result and keyboard selection opens the exact conversation. Local SQLite and PostgreSQL 17 tests cover literal matching, including case variants in Portuguese. This is not an exhaustive full-history index. |
| Account reasoning | Opening the Web composer control or re-entering AI Settings refreshes the saved preference from the same Gateway route used by the CLI. Failed Web reads do not expose stale choices, and the Web and terminal clients reject an unconfirmed write instead of displaying the request as saved. The keyboard TUI refreshes that same preference without saving it and disables the chooser on an uncertain receipt. Changes write only the reasoning key in the shared preference store. This is an account-wide preference, not a per-session edit or a claim that a provider applied the requested effort. Close and quick-reopen of AI Settings also remain visible after the previous close animation or fallback timer would have finished (tested in Chromium). |
| Text and image attachments | Noninteractive CLI text imports and Web history use the same owner-checked upload and persisted chat flow. Synthetic provider plus real SQLite/PostgreSQL 17 verified ordinary message and attachment remain separate and tools stay blocked. The CLI also accepts one normalized PNG/JPEG in a saved route with cached vision metadata, persists only its reference and caption, and is verified against a synthetic model and real storage. The Web picker and CLI discovery report the same positive cached image-to-text signal for recognized routes; a proxy using the same model name does not inherit it. Mixed attachments, live vision providers and other media are not verified. |
| Models, agent profiles, permissions and approvals | The CLI lists the Web's configured visible model IDs and owner-scoped endpoints without probing providers or exposing credentials. Exact model IDs take precedence over short aliases. The TUI shows separately registered routes even when model names match and submits the reviewed session revision. A real Gateway test verifies stale selection refusal, then selection of the exact route, and the header changes only on confirmed writes. Web's saved-turn view and the CLI share a read-only approval history for the exact current conversation; expired and superseded records do not authorize actions. The CLI can also inspect a pending-action summary. A regular bearer token does not gain decision authority. The TUI now displays review as read-only unless the Gateway confirms credential eligibility, never submits guessed decisions, and acknowledges only the exact server receipt. This does not enable interactive authentication in the TUI. Continue validating setup, configuration and the interactive review path. |
| Turn recovery | Web and the noninteractive CLI can find recent turn IDs for the exact current conversation. The CLI can also check or replay a turn without another model call. Cancellation that cannot be confirmed by the matching worker is refused. A CLI turn link opens the same saved status and completed response in a signed-in Web view without rerunning it; installed CLI and browser checks cover this read-only path. Web and CLI can explicitly watch the same saved status with bounded read-only requests; stopping the watcher does not cancel the turn. For Gateway turns they can also display the same bounded preview of already-recorded assistant text, ordered by cursor, with the saved final response kept separate. The opt-in Web HTTP strict text profile shares the same run ID and records confirmed assistant text for CLI lookup. The installed CLI followed an actual Web request over loopback through a simulated provider and read the same final after native restart and SQLite archive restore. Neither client showed buffered provider text before the completion gate released it. With the existing Web Core recovery switch enabled, a completed ordinary Web composer turn can also reference its confirmed assistant message. The Web and CLI read that exact, still-visible conversation row. Edits show up on the next read; hiding or deleting the message removes the text from the turn view. The composer offers a saved-turn link only when the authenticated server advertises an exact durable turn. That page includes the CLI watch command. The journal does not copy the text or expose live provider frames. This does not enable recovery by default or migrate unsupported rich Web turns. |
| General workflows and resume | Web and the installed CLI share a read-only view of exact persisted run summaries. The signed-in Tasks history links to that same private view and the exact CLI command without starting a run. The installed CLI shows both history timestamps in text mode. Saved notification history uses the same owner-scoped ordering and receipt timestamps in the existing Web log and CLI; the CLI never receives message bodies. Neither history consumes pending Web notices. Existing Web scheduler controls and CLI summaries are not the same lifecycle. The one-time reminder is the proven writable subset. |

In the TUI, reselecting the current conversation keeps the unsent draft.
A conversation that disappeared after listing does not replace the current
one. The session picker also keeps the controls for an active turn:
creating or switching conversations waits until the turn finishes or is
cancelled. If another client restores a conversation after it appears
in the TUI archive picker, selecting the stale result keeps the current
draft and focus. Opening the restored conversation requires a new
selection from the active list. A stale CLI history offset reports the
latest available offset without automatically fetching or changing the
requested page. The CLI rejects contradictory page bounds or malformed
rows instead of printing partial history. Hidden rows can still make a
valid page shorter than its recorded bound. Gateway settings, history
and export report 503 if stored data cannot be read, distinct from an
absent or inaccessible conversation. A CLI conversation edit with a reviewed revision only
reports success after the Gateway confirms the next revision and the
requested settings it can compare exactly. An unconfirmed edit is not
retried.
Installed `chat --json` emits one JSON result only after confirming
the saved final text and completion event. Failure or cancellation
does not print a partial or successful JSON result. The TUI confirms an
exact new-conversation identity before opening it. If startup creation
is uncertain, refreshing checks the saved list without repeating the
write; manual creation retains the typed name and requires reopening
the list before retrying. The terminal dashboard and active chat both
show whether a named local connection was selected, without implying
anything about the current provider or account identity.
In the keyboard TUI, an archived search result is verified before
opening. If it disappeared, the original composer keeps its draft
and focus; a concurrently restored hit stays read-only. Selecting a
current-conversation search hit can refresh recent confirmed history in
place while idle, preserving the draft and cursor. It does not replace
an active stream or an unconfirmed page.
For model edits, the highlighted conversation must also be the
open active conversation. The keyboard picker shows its exact ID.
After an unconfirmed change, `R` reads the latest routes and revision
for that conversation without another write. The user must explicitly
select a route again. At phone width, keyboard opening of the Web
picker focuses search and Escape returns to the trigger; a touch tap
does not request keyboard focus.
In Web agent settings, if a selected profile can no longer be read,
the picker and unsaved draft stay on the previously loaded profile;
signed-in Chromium covers desktop and phone viewports. The Web Default
Chat provider and model wait for the exact save receipt before the next
selection in that tab. If the save cannot be confirmed, the UI reads
the stored value instead of retrying the write. Native Chromium tested
desktop and phone viewports; simultaneous writes from multiple tabs
are not covered.
In the Web workspace picker, typing a path does not allow saving it
until it has been browsed and confirmed; older browse responses cannot
overwrite newer input. The installed CLI verified the persisted folder in
local desktop and phone-viewport Chromium tests. Shortcut changes in Web
settings wait for a matching save receipt.
An uncertain write rereads the saved bindings rather than retrying.
If the read also fails, further shortcut edits are disabled until
reload. Native Chromium verified desktop and emulated phone behavior.
The primary Library Archive also discards delayed results from a previous
modal opening; a
conversation restored during that request stays out of the reopened list.
The standalone fallback Archive also rejects an older search response
after a newer filter and ignores overlapping pagination reads.

The terminal tool-name inventory (F10) uses the same authenticated read
as the installed CLI. It distinguishes no advertised tools from an
unconfirmed result and does not fetch schemas or authorize execution.
Both terminal clients reject duplicate or ambiguous advertised
identities without showing partial results. Textual keyboard Help is
scrollable in narrow terminals and does not change the current draft
or request Gateway data. An installed terminal client opened two named
owner profiles on the same local Gateway. Each opened its own existing
conversation with an empty composer and no new turns; a draft typed
under the first owner did not appear in later launches.
The local Textual pilot preserved keyboard focus and draft on close;
the built wheel includes the inventory module.
The keyboard TUI can list the exact conversation's recent saved turns
and open a selected turn through the same read-only Gateway projection
as Web and CLI. If the saved-turn list is empty or unavailable, pressing
R explicitly rechecks the same conversation without closing the panel
or losing the draft. The check is read-only and coalesces repeated
keypresses while it is in flight. A packaged TUI witness reads a reply created by the
signed-in Web fixture on the same loopback Gateway and matches the
installed CLI's ID and saved text. An explicit, bounded TUI watch also
follows that projection to a saved final reply. Stopping, closing,
timing out, or selecting a different turn does not cancel inference or
apply an approval. The keyboard TUI also offers an opt-in, bounded
preview using the same Gateway text cursor as Web and CLI. A packaged
TUI witness confirms that already released text remains literal and
separate from the final reply; tool metadata is excluded and the view
clears when the final reply is available. This does not authorize
streaming unreleased provider output. The Web saved-turn page warns
about unconfirmed effects when recovery marks a turn interrupted,
including when a read-only watch sees the transition. The browser does
not retry the turn. The installed CLI reports a turn status only from
an exact receipt with a recognized state and valid conversation ID.
If a read-only CLI watch loses confirmation, it stops rather than
retrying and makes it clear that watching the same turn does not rerun
it. The TUI names the exact saved turn it will recheck even if another
row is highlighted. Both terminal clients warn that interrupted effects
are unconfirmed. In the Web view, a keyboard user focused on Watch
moves to the returned status when that button becomes unavailable;
focus stays where the user moved it during a background check.
The Web recent-turn list labels its exact originating turn, even when
a newer turn is present. The keyboard TUI reports an unconfirmed
approval preview without offering a decision or taking focus from
the composer.
When a pending preview is absent, CLI `approvals show` can report the
same exact settled approval from the bounded history of that owner
and conversation. It does not recreate a live action, offer a decision,
or inspect a different conversation.

The installed keyboard TUI also opens the latest 20 workflow notification
receipts with F7. Signed-in Chromium, the installed CLI and the installed
TUI agree on receipt order, status and timestamps for one owner on the
same local native Gateway. The terminal lists metadata only, excludes
other accounts, and refuses oversized or unreadable responses. Opening
and closing the panel does not change the conversation or consume a
notice. This verifies receipt history, not scheduler management or
Telegram delivery.

The installed CLI can filter saved workflows by the same Active or Paused
schedule state as the Web Tasks chips. The Gateway filters before the result
limit, and the CLI rejects an unconfirmed filter rather than treating an old
server's full list as a confirmed match. The installed keyboard TUI
opens the same owner-scoped filter with F4, then A for Active or P for
Paused. It starts with 20 summaries. M shows 20 more at a time up to the Gateway's
100-row cap, and R refreshes the current filter. Both retain the selected
workflow when it still appears. Enter opens up to 20 saved runs for the selected workflow only. The TUI
requires the exact identity in the response, reports the current
schedule separately from saved runs, and clears both on an unsuccessful
refresh. It distinguishes queue
time, start, finish, a pending stop and an unconfirmed worker outcome.
The local Gateway exercise confirms that these views read but do not
start, pause, or retry workflows.

The Web Activity stop control names the exact run it is stopping. It
confirms an aborted receipt only after the owning worker finishes
cancellation. For a control-aware remote worker, a separately acknowledged
request stays pending in shared Web and CLI history while that worker
owns the receipt. A stale row cannot stop a different run. The paired CLI
does not inherit interactive browser stop authority for general workflows.
A native Chromium test delays the matching pending-stop response; returning
to Tasks keeps that tab visible while the pending confirmation still appears.
The response is a browser fixture, not a test of worker cancellation.
A separate native Gateway/worker rehearsal stops the inert fixture
process before acknowledgment and advances its disposable lease to
expiry. Web and CLI show an unconfirmed worker outcome while the
lease is expired. A fresh process runs recovery twice without starting
another action and stores an aborted receipt with delivery still
uncertain. The schedule stays paused. Recovery now records a durable
marker alongside the aborted receipt. A restarted native Gateway
returns that same receipt and warning to the signed-in Web and installed
CLI without repeating the action; the TUI renders the same safe summary.
A cooperative stop does not show this warning. The change was checked
on SQLite and an existing PostgreSQL 17 schema. Older aborted receipts
without a marker are not reclassified from private errors. None of
these checks uses a real external action or guarantees delivery.

- Align Web, CLI, TUI and Telegram authentication, permissions, agent
  selection, model/account profiles, CWD, approval policy, YOLO state,
  tool status, streaming/replay, errors and session recovery.
- Retire the legacy Chat/Agent UI split after supported clients migrate;
  keep versioned API compatibility and documented deprecations.
- Ensure user/agent profiles, memory settings, conversations and
  preferences remain coherent across devices and adapters.
- Validate real mobile/desktop Web, keyboard-only TUI, installed
  local/remote CLI, Telegram messages/attachments/approval workflows,
  accessibility and hostile-client authorization tests.
- Verify clients never show fabricated tool execution, stale approvals
  as executable, or conflicting durable turn results.

**Done when:** the same authorized agent/session can be accessed and
operated safely from all four clients, with consistent capabilities,
denials, recovery and UX, backed by live acceptance evidence.

### M7 — Installation, operational reliability and distribution

**Partially implemented foundation; this is the former M6, renumbered
without resetting historical release accomplishments.**
 CI-gated semantic-release published the initial [v0.1.0 GitHub Release](https://github.com/isyuricunha/mnerys/releases/tag/v0.1.0) and the AMD64/ARM64 GHCR image build completed successfully. The subsequent [v0.2.0 GitHub Release](https://github.com/isyuricunha/mnerys/releases/tag/v0.2.0) and its ARM64/AMD64 container-build and version-tag workflow jobs have completed successfully after CI. A disposable PostgreSQL 17 custom-archive drill verifies restoration of current Gateway settings, a normal Web reply bound to its original row, turn discovery and reminder receipts without repeating effects. Removing that reply from the restored copy leaves the source intact. A separately installed remote client was upgraded from a wheel built at the v0.19.0 tag to a development wheel, then rolled back in the same environment. The old client continued the exact new conversation against a loopback Gateway fixture, preserving the profile and token. This is client rollback evidence, not published-binary validation. A separate native SQLite rehearsal ran the server from the local `v0.19.0` source tag, made and verified a stopped-writer snapshot, and booted the development server from a separate restore. The same account, token, and conversation worked in the signed-in Web export and installed CLI. On rollback, the tagged server opened a fresh restore of the original snapshot while the candidate directory retained its own change. No provider request was replayed. This verifies rollback by restoring a snapshot, not by running old code against a migrated database; it is local Linux AMD64 source evidence, not a published-binary or container test. A Chromium service-worker activation/offline test verifies that obsolete Mnerys asset caches are retired while a sibling cache on the same origin is preserved and never serves Mnerys JavaScript. The local backup CLI has been tested with custom data directories, an active SQLite WAL writer, a corrupt database, and a failed restore activation. It preserves the last good archive and the existing directory in those failure cases. On Linux AMD64, the installed CLI wheel boots the real native app against a fresh SQLite data directory from a new Python 3.11 virtual environment populated from the declared server requirements. The normal Web login and token workflow connects the CLI. The account, onboarding, opt-in and ordinary Web-origin turns, and owner-only profile memory survive both a process restart and a local archive restore into a separate directory. The test used cached package artifacts and a loopback simulated model. It proves clean Python dependency installation and local behavior on that host, not provisioning a clean OS, Docker or ARM runtime, multi-store production recovery, or live provider inference. The [release automation](deployment/RELEASE_AUTOMATION.md) and [0.1.0 notes](releases/0.1.0.md) document the foundation. A coordinated stopped-writer PostgreSQL 17 and data-directory drill now boots the restored native app. The original account, existing chat token, onboarding progress and exact saved Web answer survive; edits to the restored database and restored preferences leave the source unchanged. This verifies a synthetic two-store recovery, not every auxiliary integration, Docker/ARM or a production cutover. A separate native SQLite-to-PostgreSQL 17 rehearsal verifies that migration preflight does not start or modify the configured application database. The same synthetic login, chat token, conversation and onboarding progress survive the backend switch, while a PostgreSQL-only edit leaves the original SQLite file unchanged. It exercises a stopped-writer fixture, not transport of live application writes or an automatic reverse migration. Clean-machine installation and broader runtime compatibility remain pending.

A disposable native upgrade rehearsal for Telegram's exact-turn-status
schema preserved an older reply-target row and saved answer in SQLite and
PostgreSQL 17. The candidate rejected the old PostgreSQL schema before
migration. After migration the native app read the same answer, and the
old app read it again from a separate verified pre-upgrade restore.
This tested local source builds and stopped writers, not a deployed
container rollback or a live database upgrade.

A separate local SQLite rehearsal checked the optional workflow recovery
marker against the preceding source version. The older CLI still reads
the same aborted receipt from the newer Gateway but cannot display the
uncertainty warning. On a stopped copy of the upgraded data, the older
Gateway ignores the marker and the newer Gateway reads it again after
re-upgrade. A separately restored pre-upgrade snapshot returns to the
original state. No recovered action was redispatched. These were local
source builds, not a production rollback or published-package guarantee.
Docker Compose v5.7.0 rendered the base, AMD and NVIDIA configurations
with default and explicit settings. The standalone GPU configurations
matched the corresponding overlays. Config rendering did not require a
daemon and does not verify startup, drivers or hardware.

The local CLI wheel, source archive and wheel rebuilt from that archive
without Git include the same AGPL license as the source tree. A fresh
remote-client install does not pull in the server stack or the optional
TUI. This verifies local artifacts, not a published release. Separately,
the downloaded [v0.19.0 CLI wheel](https://github.com/isyuricunha/mnerys/releases/tag/v0.19.0)
matched the release asset digest and installed in fresh Python 3.11
environments on Linux AMD64. With a disposable native Gateway and a
synthetic local provider, the installed CLI connected, listed models, and
sent one turn. The installed TUI opened the exact saved reply without
starting another turn. This tests the published wheel, not signed
provenance, a clean OS, ARM64, or the unpublished licensing fix. The
published v0.19.0 source archive also rebuilt offline twice outside Git
on Linux AMD64 with CPython 3.13.5. Both wheel hashes matched the
published wheel exactly. A fresh Python 3.13.5 environment installed the
rebuilt base client without Textual or Uvicorn and reported v0.19.0.
This checks an additional Python runtime and the historical source
archive, not every supported version or the newer package metadata.
On a later candidate, an offline local-only version tag produced three
identical CLI wheels, including one built outside Git from the source
archive. The release verifier accepted the tagged artifacts and rejected
the untagged development build. It also checks that the external
artifact filename, the archive's metadata path and the unique name and
version agree with the tag. The rebuilt wheel installed with its
AGPL license and without server or optional TUI dependencies. This is
a local packaging check, not a published release or signed provenance.
A fresh offline server environment also booted the native app with no
configured provider. Browser first-admin setup, token creation and
a fresh sign-in after restart shared the same saved checklist with
the installed CLI. This check used Linux AMD64 and local SQLite; it
does not establish provider, vector-store, clean-OS or ARM readiness.
Backup verification and check-only restore reject an archive that cannot
represent a consistent file tree, without extracting it or touching the
destination. Structural verification alone is not a SQLite restore check.
A separate fresh CPython 3.12 installation exposed an HTTP 500 with
FastAPI 0.165.1 and OpenTelemetry API 1.46.0 even though dependency
metadata passed. The requirements now exclude that incompatible API
range until FastAPI supports the stabilized logger signature. The
default HTTP middleware regression and a native startup with
OpenTelemetry 1.45.3 passed, including login and saved checklist after
restart. A separate fresh CPython 3.11.18 install also resolved
OpenTelemetry 1.45.3. The installed CLI started the native Gateway and
recovered the same checklist and turn after restart and SQLite
backup/restore using a simulated provider. Neither run proves a real
provider connection, clean-OS install, ARM or container boot.
A separate offline rehearsal used the documented per-user source install
on CPython 3.11.18 for both base CLI and the optional Textual extra.
The base CLI authenticated to a disposable native Gateway without
triggering inference, and its installed AGPL license matched the
repository. Python 3.10.22 refused the candidate wheel as required
by its Python 3.11 minimum. This is candidate evidence, not a change
to historical release metadata. The packaging suite also rebuilds the
source archive outside Git and compares it to an independently built
checkout wheel, including package contents, dependency metadata, wheel
tag and console entry point. Base and TUI-extra wheels installed locally
on CPython 3.13.5 without server dependencies; this is not a full server
or ARM runtime test. On Linux AMD64, a clean CPython 3.14.10 base install
queried the authenticated loopback Gateway without server or TUI
packages, and an independent TUI-extra install read advertised tools
from F10. A Git-free rebuild from the source distribution produced an
identical wheel. That verifies candidate client compatibility and
artifact reproduction, not a published release. An isolated per-user
CLI install also rehearsed upgrade, rollback and reinstall using the official published
v0.19.0 wheel and a source-built candidate with a native Gateway.
The legacy connection worked throughout. A connection created by
the newer client had to be reconnected after downgrading, without
changing the saved Gateway conversation. This is client rollback
evidence, not a server, database or container rollback test.

Separately, on 2026-12-04 the public GHCR tags `v0` and `v0.19.0` returned
the same OCI index. The published Linux AMD64 and ARM64 manifests and
configuration blobs matched the advertised digests, sizes and platform
metadata. This registry-only check did not download image layers, verify
signed provenance, or boot either image with Compose.

- Maintain the distinct [installation profiles](deployment/INSTALLATION_PROFILES.md) for the **lightweight remote CLI/TUI client**, **native full server**, and **optional Docker Compose**. Validate each profile on a clean machine before closing M7. The [Compose rehearsal](deployment/INSTALLATION_PROFILES.md#clean-host-compose-acceptance-and-recovery) defines isolated boot, authenticated readiness, replacement and rollback; the config render checks project/bind/port isolation but does not complete the AMD64 or ARM64 runtime gate.
- Maintain a persistent private preview over Tailscale with a stable endpoint, real checks, controlled restarts and verified rollback. **Strict zero downtime is not a requirement.**
- Provide backup/restore and upgrade/migration paths for each supported persistence backend. Test PostgreSQL 17 restoration rather than assuming backup files are usable.
- PostgreSQL 17 schema initialization and the SQLite-to-PostgreSQL migration rehearsal use separate disposable databases. The migration still refuses a populated target. An isolated PostgreSQL 17.12 rehearsal verified the first generated ID after copying SQLite IDs and rollback when the destination ID range is already exhausted.
- Define stable CLI configuration and API compatibility/versioning before public distribution.
- Use Conventional Commits and GitHub Actions + semantic-release starting from `0.1.0`, when release criteria are met. Maintain version-family container tags such as `v0`, `v1` and `v2` in addition to immutable version tags.
- Preserve AGPL-3.0 obligations and third-party notices. Keep the mascot artwork under its separate license.
- Run reliability, security and installation checks before promoting a public release. Native preview probes bypass ambient proxies and redirects, and ask for cache revalidation; loopback tests verify the selected service and commit, not a private rollout.

The hosted PR-metadata workflow was blocked by the public repository
default restriction on `pull_request_target`. The local candidate
validates title and description on `pull_request` with read-only
permissions, no checkout and no repository secrets. Labels and
comments are now maintainer-managed, including conflict triage.
Before publishing, verify any protection rule that references the
retired conflict check; do not enable a broad exception to the
[event policy](https://docs.github.com/en/actions/reference/security/securely-using-pull_request_target).
Local lint and validator tests do not verify hosted event delivery.

A native witness executed the shipped container entrypoint source and
application command twice. Fresh startup and replacement preserved
authenticated readiness, SQLite integrity and saved data across
SIGTERM. Account, ownership and privilege-drop commands were safely
simulated; neither Docker images, bind mounts, actual container
privileges nor AMD64/ARM64 container runtime were exercised.

The local archive verifier and staged restore reject an incomplete tar
boundary even if the enclosing gzip stream is valid. A disposable
snapshot regression preserved both the prior valid archive and the
original data when the transferred copy was incomplete.

**Done when:** a clean machine can install each documented profile, connect to the correct backend, recover from a failed update, and use published releases without any private maintainer configuration.

## Engineering principles and non-goals

- **Single source of truth for agent behavior:** no duplicated Python/TypeScript agent engines just to support different frontends.
- **Permission authority lives server-side:** auditable, granular approvals for local tools, remote tools and MCP; untrusted skills, webpages and memories never override authority.
- **Privacy by default:** no internal IPs, Tailscale names, hostnames, credentials, topology, real user content or environment dumps in public docs, logs, fixtures, commits or screenshots.
- **Small minimal installation:** optional integrations must not force a large dependency stack.
- **Durable changes:** schema compatibility, migrations, integration tests, observability, safe rollback, existing settings and user data are prioritized over quick rewrites.
- **Not a fork tracking upstream:** Hermes and Odysseus are references, not dependencies that determine Mnerys's future.
- **No unnecessary zero-downtime complexity:** deploys use validation and rollback, with brief controlled downtime when necessary.

## Roadmap maintenance

- Every milestone is **planned** until merged code, tests and verified runtime behavior justify marking it implemented.
- Record key design decisions and migration constraints under `/docs` alongside code changes. Keep the README linked to this roadmap.
- Public docs use placeholders; operational/private addresses and credentials stay outside Git.
- The inherited [Odysseus roadmap](archive/odysseus/ROADMAP.md) is retained for provenance. **Do not add Mnerys plans to that historical document.**
