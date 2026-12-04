"""Transport-neutral full Web turn composition (prepare stage).

Parity and security tests for the admitted Gateway composition that the
production Web route uses instead of orchestrating policy itself. No HTTP
app, live model or real database is used.
"""

from types import SimpleNamespace

import pytest

from src.gateway_admission import AdmissionDenied, AdmittedSession, Principal
from src.gateway_turns import GatewayTurns, WebTurnComposition
from src.tool_approvals import ToolApprovalStore
from src.tool_capabilities import capabilities_for_action
from src.turn_service import TurnService
from tests.test_mnerys_gateway_composed_tools import configured
from tests.test_mnerys_gateway_turn_composer import FakePorts


class WebComposePorts(FakePorts):
    """Accepts the inherited user/private writes like the legacy Web ports."""

    def __init__(self):
        super().__init__()
        self.private_writes = []

    def append_user_message(
        self, session, _handler, preprocessed, *,
        incognito, interaction_mode, auto_escalated, profile_scoped=False,
    ):
        assert incognito is False
        self.operations.append(("save_user", interaction_mode))
        session.messages.append({
            "role": "user", "content": preprocessed.user_content,
        })

    def append_private_message(self, session_id, role, content, metadata):
        self.operations.append(("private", session_id, role))
        self.private_writes.append({"role": role, "content": content})
        return {"role": role, "content": content}

    def private_messages(self, session_id):
        return list(self.private_writes)


@pytest.fixture()
def web_build(monkeypatch):
    admission, session, ports, _options = configured(monkeypatch)
    ports = WebComposePorts()

    def build(**overrides):
        values = {
            "admission": admission,
            "session": session,
            "session_id": session.id,
            "message": "List my notes",
            "chat_mode": "agent",
            "privileges": {},
            "global_disabled_tools": (),
            "browser_tools": frozenset(),
            "ports": ports,
            "chat_handler": SimpleNamespace(upload_handler=None,
        validate_and_extract_preset=lambda _preset: (
            0.8, 256, "", "", {}, None,
        )),
            "chat_processor": SimpleNamespace(),
            "allowed_models": None,
        }
        values.update(overrides)
        return WebTurnComposition(**values), admission, session, ports

    return build, admission, session, ports


@pytest.mark.asyncio
async def test_web_agent_turn_prepares_inventory_and_contract(web_build):
    build, _admission, session, _ports = web_build
    composition, _a, _s, _p = build()
    prepared = await GatewayTurns(TurnService()).compose_web_turn(composition)
    assert prepared.context_owner == "alice"
    assert prepared.chat_mode == "agent"
    assert prepared.context is not None
    assert prepared.turn_contract is not None
    assert prepared.turn_contract.executable
    assert prepared.request_authority.bound_to(
        owner="alice", session_id=session.id,
    )
    # The inherited Web context port appended the user turn once.
    assert [item["role"] for item in session.messages] == ["user"]


@pytest.mark.asyncio
async def test_web_chat_turn_composes_bound_authority_without_contract(web_build):
    build, _admission, session, _ports = web_build
    composition, _a, _s, _p = build(chat_mode="chat")
    prepared = await GatewayTurns(TurnService()).compose_web_turn(composition)
    assert prepared.chat_mode == "chat"
    assert prepared.context is not None
    assert prepared.turn_contract is None
    assert prepared.request_authority.bound_to(
        owner="alice", session_id=session.id,
    )
    assert [item["role"] for item in session.messages] == ["user"]


@pytest.mark.asyncio
async def test_forged_admission_never_reaches_the_intent_chain(web_build):
    build, _admission, session, _ports = web_build
    forged = AdmittedSession(Principal("alice", "browser"), session.id)
    composition, _a, _s, _p = build(admission=forged)
    with pytest.raises(AdmissionDenied):
        await GatewayTurns(TurnService()).compose_web_turn(composition)


@pytest.mark.asyncio
async def test_foreign_owner_composition_is_rejected(web_build):
    build, _admission, session, _ports = web_build
    session.owner = "mallory"
    composition, _a, _s, _p = build()
    with pytest.raises(AdmissionDenied):
        await GatewayTurns(TurnService()).compose_web_turn(composition)


@pytest.mark.asyncio
async def test_denied_approval_short_circuits_before_context_io(web_build):
    build, _admission, session, _ports = web_build
    store = ToolApprovalStore()
    pending = store.create(
        owner="alice", session_id=session.id, origin_run_id="web-deny-run",
        tool_name="manage_notes", content='{"action":"add"}', workspace=None,
        request_text="Add a note",
        continuation_query="Add a note",
        external_untrusted_context_seen=False,
        capabilities=capabilities_for_action("manage_notes", '{"action":"add"}'),
        selected_tools={"manage_notes"},
        request_authority=None,
    )
    composition, _a, _s, _p = build(
        tool_approval_id=pending.approval_id,
        tool_approval_decision="deny",
        approval_store=store,
    )
    prepared = await GatewayTurns(TurnService()).compose_web_turn(composition)
    assert prepared.approval_denied is True
    assert prepared.context is None
    assert prepared.request_authority is None
    assert store.peek(pending.approval_id) is None


@pytest.mark.asyncio
async def test_incognito_composition_strips_identity_tools(web_build):
    build, _admission, session, _ports = web_build
    composition, _a, _s, _p = build(incognito=True)
    prepared = await GatewayTurns(TurnService()).compose_web_turn(composition)
    assert prepared.tool_policy.blocks("manage_memory")
    assert prepared.tool_policy.blocks("search_chats")
    assert prepared.tool_policy.blocks("manage_skills")


@pytest.mark.asyncio
async def test_active_email_composition_denies_compose_tools(web_build):
    build, _admission, session, _ports = web_build
    composition, _a, _s, _p = build(
        active_email={"uid": "7", "folder": "INBOX", "account": ""},
    )
    prepared = await GatewayTurns(TurnService()).compose_web_turn(composition)
    assert prepared.tool_policy.blocks("send_email")
    assert prepared.tool_policy.blocks("reply_to_email")
    assert prepared.tool_policy.blocks("create_document")


@pytest.mark.asyncio
async def test_composition_requires_context_ports(web_build):
    build, _admission, session, _ports = web_build
    composition, _a, _s, _p = build(ports=None)
    with pytest.raises(AdmissionDenied, match="ports"):
        await GatewayTurns(TurnService()).compose_web_turn(composition)


def _pending_bash(store, session):
    return store.create(
        owner="alice", session_id=session.id, origin_run_id="web-approval-run",
        tool_name="bash", content='{"command":"ls"}', workspace=None,
        request_text="da um ls ai",
        continuation_query="da um ls ai",
        external_untrusted_context_seen=False,
        capabilities=capabilities_for_action("bash", '{"command":"ls"}'),
        selected_tools={"bash"},
        request_authority=None,
    )


@pytest.mark.asyncio
async def test_approval_continuation_composes_without_composer_text(web_build):
    """The production Web sends an empty message with the approval decision."""
    build, _admission, session, _ports = web_build
    store = ToolApprovalStore()
    pending = _pending_bash(store, session)
    composition, _a, _s, _p = build(
        message="",
        tool_approval_id=pending.approval_id,
        tool_approval_decision="approve",
        approval_store=store,
    )
    prepared = await GatewayTurns(TurnService()).compose_web_turn(composition)
    # The sealed record, not the empty form state, restores the query.
    assert prepared.message == pending.continuation_query
    assert store.peek(pending.approval_id) is None


@pytest.mark.asyncio
async def test_approval_cannot_enter_agent_when_account_permission_was_removed(web_build):
    build, _admission, session, _ports = web_build
    store = ToolApprovalStore()
    pending = _pending_bash(store, session)
    composition, _a, _s, _p = build(
        message="", chat_mode="chat", privileges={"can_use_agent": False},
        tool_approval_id=pending.approval_id,
        tool_approval_decision="approve", approval_store=store,
    )
    with pytest.raises(AdmissionDenied, match="Agent"):
        await GatewayTurns(TurnService()).compose_web_turn(composition)
    assert store.peek(pending.approval_id) is pending


@pytest.mark.asyncio
async def test_denial_remains_available_after_agent_permission_removed(web_build):
    build, _admission, session, _ports = web_build
    store = ToolApprovalStore()
    pending = _pending_bash(store, session)
    composition, _a, _s, _p = build(
        message="", chat_mode="chat", privileges={"can_use_agent": False},
        tool_approval_id=pending.approval_id,
        tool_approval_decision="deny", approval_store=store,
    )
    prepared = await GatewayTurns(TurnService()).compose_web_turn(composition)
    assert prepared.approval_denied and store.peek(pending.approval_id) is None


@pytest.mark.asyncio
async def test_denied_approval_composes_without_composer_text(web_build):
    build, _admission, session, _ports = web_build
    store = ToolApprovalStore()
    pending = _pending_bash(store, session)
    composition, _a, _s, _p = build(
        message="",
        tool_approval_id=pending.approval_id,
        tool_approval_decision="deny",
        approval_store=store,
    )
    prepared = await GatewayTurns(TurnService()).compose_web_turn(composition)
    assert prepared.approval_denied is True
    assert prepared.context is None
    assert prepared.request_authority is None
    assert store.peek(pending.approval_id) is None


@pytest.mark.asyncio
async def test_plain_composition_still_requires_nonempty_message(web_build):
    build, _admission, _session, _ports = web_build
    composition, _a, _s, _p = build(message="   ")
    with pytest.raises(AdmissionDenied, match="Invalid composed Web turn inputs"):
        await GatewayTurns(TurnService()).compose_web_turn(composition)


@pytest.mark.asyncio
async def test_private_profile_does_not_offer_the_account_memory_tool(web_build, tmp_path, monkeypatch):
    from src.agent_profiles import AgentProfileStore
    from src.gateway_agent_profile_context import load_admitted_profile_context

    build, admission, session, _ports = web_build
    monkeypatch.setattr("src.constants.DATA_DIR", str(tmp_path))
    AgentProfileStore(tmp_path).put("alice", "empty", "Empty", {})
    profile = load_admitted_profile_context(admission, session, session.id, profile_id="empty")
    composition, *_ = build(profile_context=profile, message="List my saved memories")
    prepared = await GatewayTurns(TurnService()).compose_web_turn(composition)
    assert prepared.tool_policy.blocks("manage_memory")
    assert "manage_memory" in prepared.disabled_tools
