# Architecture Documentation

The [Mnerys roadmap](../ROADMAP.md) tracks the Python Agent Core,
authoritative Gateway, and client parity. The native Web application
also serves the authenticated Gateway v1 API used by the installed
[CLI](M3_ACCEPTANCE.md) and [TUI](M4_ACCEPTANCE.md); the Gateway is not a
separate service. [Durable turn records and typed events](M2_3_DURABLE_TURNS.md)
are implemented for the supported paths. The [private Telegram connector](TELEGRAM_CLIENT.md)
uses the shared conversation and documents its own limits. The roadmap
tracks remaining parity and live acceptance separately.

## Historical M1 and M2.1 foundations

The [M1 exit review](M1_EXIT_REVIEW.md) closes the **audit-and-contract-design scope only** and preserves all operational Gateway, multi-transport and durability gates for the [M2 implementation plan](M2_GATEWAY_IMPLEMENTATION_PLAN.md). The M1 audit documents inherited behavior and **proposes** a shared contract. Opt-in process-local SSE replay cursors, the first internal TurnService extraction, typed Gateway session admission, a read-only session ownership lookup port, account privilege-denial preparation and shared message persistence serialization are implemented. Experimental incarnation-fenced background delivery and cache reconciliation are tested **without production activation**. The inherited session append/cache failure path and agent metadata tool double-write issue have targeted compatibility fixes. The first [M2.1 authority extraction](M2_GATEWAY_IMPLEMENTATION_PLAN.md#m21--finish-the-internal-authority-and-turn-boundary) now uses `GatewayTurns.build_authority` with a verified admission proof to construct the Web stream's initial request authority, without independent owner/session inputs and with delegated-credential denial retained. Exact-approval continuation authority and decision validation/consumption now pass through this facade. The original approval store retains destructive single-use semantics, the Web adapter retains HTTP credential checks and card reconciliation, and the dispatcher still claims sealed operations. Owner-scoped foreground fallback policy, candidate/descriptor selection and per-candidate non-persistent context shaping now also pass through the same admitted facade for both non-stream and streaming Chat. Final prompt selection now also checks context ownership, preserves exact-approval continuation history and guards internal-tool content as untrusted data through `GatewayTurns`. The [shared context builder](../../routes/chat_helpers.py) now has an HTTP compatibility wrapper and a request-independent `build_chat_context_core` accepting a trusted owner and a message-event callback; the [admission guard](../../src/gateway_context_admission.py) binds both Web endpoints to their issued session and verifies the HTTP principal before preprocessing. An [M2.1 context-port contract](M2_CONTEXT_SERVICE_PORTS.md) now defines injectable operations for the existing preset, preprocessing, preference, attachment, memory/RAG, message-write, model identity, YouTube attribution, clock, history and context-window services. The legacy adapter delegates to the original providers without duplicating their storage or engine. Remaining helpers, storage, model execution and actual context-state commits still depend on inherited components. These early seams reused the inherited agent loop and run manager; the M1 and M2.1 design and extraction work did not, by itself, establish the later durability or installed-client acceptance gates.

- [M1 design exit review](M1_EXIT_REVIEW.md) — completed design deliverables, verified scope and explicit operational limits.
- [M2 Gateway implementation plan](M2_GATEWAY_IMPLEMENTATION_PLAN.md) — prioritized Core/Gateway extraction, durable-state migration, real transport acceptance, rollback gates.
- [M2.1 executable-turn exit gate](M2_1_EXIT_GATE.md) — first direct Gateway/Agent Loop proof and four explicit remaining acceptance gates.
- [M2.1 typed direct-turn events](M2_1_TYPED_TURN_EVENTS.md) — transitional filtered Python event stream and completion snapshot without changing production Web SSE.
- [M2.1 context service ports](M2_CONTEXT_SERVICE_PORTS.md) — implemented injectable dependencies, current legacy adapter, security boundaries and remaining coupling.
- [M1 audit of the inherited runtime](AGENT_CORE_GATEWAY_M1_AUDIT.md) — verified source map, existing security seams and extraction order.
- [Proposed Gateway / Agent Core contract](GATEWAY_AGENT_CONTRACT.md) — draft entities, responsibilities, events, approvals and compatibility gates.
- [M1 contract regression baseline](M1_CONTRACT_TEST_BASELINE.md) — Web owner/scope/cancellation characterization and shared admission regressions, plus remaining integration gaps.
- [Session revisions and concurrency migration](SESSION_REVISION_MIGRATION.md) — isolated SQLite/PG17 CAS prototypes, schema dependencies, rollback, recovery and phased rollout.
- [Session writer inventory](SESSION_WRITER_INVENTORY.md) — identified legacy mutation paths, incarnation fencing, migration gates and remaining test gaps.
- [Agent turn contract](agents/AGENT_TURN_CONTRACT.md)
- [Background tool jobs](agents/BACKGROUND_TOOL_JOBS.md)
- [Skills lifecycle](skills/skills-lifecycle.md)

The imported runtime analysis and evidence remain in [runtime-decomposition](../runtime-decomposition/COMPARISON_PROTOCOL.md). For changes, verify the current source, tests, data compatibility and permission boundaries before treating earlier design notes as current guarantees.
