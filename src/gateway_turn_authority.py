"""Internal M2.1 request-authority construction from trusted session admission.

This is not a public Gateway endpoint. Identity and session ownership are
validated by the existing HTTP adapter before an authority is built.
"""
from collections.abc import Iterable
from dataclasses import replace
from typing import Any

from src.agent_runtime.authority import RequestAuthority, create_request_authority
from src.gateway_admission import AdmittedSession, AdmissionDenied, require_admitted_session
from src.gateway_approval_decisions import require_telegram_approval_authority
from src.gateway_execution_policy import execution_limits_for_admission
from src.tool_policy import ToolPolicy
from src.tool_approvals import ExactToolApproval, PendingToolApproval, _normalized_workspace


def authority_for_admitted_turn(
    admission: AdmittedSession,
    request_text: str,
    *,
    workspace: str | None,
    history: Any,
    policy: ToolPolicy,
    client_runtime_context: Any = None,
    active_document: bool = False,
    image_attachment: bool = False,
    capabilities: Iterable[str] = (),
    internal_tool_request: bool,
    exact_approval: ExactToolApproval | None = None,
    session: Any = None,
    telegram_decision: Any = None,
) -> RequestAuthority:
    """Bind policy to an admitted owner/session, including delegated limits.

    The internal-tool flag is derived by a trusted adapter, not client content.
    """
    session_id = require_admitted_session(admission)
    if not isinstance(policy, ToolPolicy) or type(internal_tool_request) is not bool:
        raise AdmissionDenied(403, "Invalid server turn authority context")

    owner = admission.principal.owner_id
    if exact_approval is not None:
        if internal_tool_request or (admission.principal.delegated and telegram_decision is None):
            raise AdmissionDenied(403, "Tool approval requires interactive user authority")
        if not isinstance(exact_approval, ExactToolApproval):
            raise AdmissionDenied(403, "Invalid server tool approval")
        pending = exact_approval.pending
        if (
            not isinstance(pending, PendingToolApproval)
            or pending.owner != str(owner or "").strip().casefold()
            or pending.session_id != session_id
            or pending.workspace != _normalized_workspace(workspace)
        ):
            raise AdmissionDenied(409, "Approval does not belong to this session or workspace")
        original = pending.request_authority
        if original is not None and (
            not isinstance(original, RequestAuthority)
            or original.owner != str(owner or "").strip().casefold()
            or original.session_id != session_id
            or _normalized_workspace(original.workspace) != pending.workspace
        ):
            raise AdmissionDenied(409, "Approval authority is not bound to this session")
        authority = original or RequestAuthority.empty(
            owner=owner, session_id=session_id, workspace=workspace,
        )
        if telegram_decision is not None:
            require_telegram_approval_authority(admission, session, pending, "allow_once", telegram_decision)
            # The exact one-use approval remains the only admissible action;
            # the transport never inherits general operation grants.
            authority = replace(authority, grants=())
    elif telegram_decision is not None:
        raise AdmissionDenied(403, "Telegram cannot derive new tool authority")
    elif internal_tool_request:
        authority = RequestAuthority.empty(
            owner=owner, session_id=session_id, workspace=workspace,
        ).restrict(policy)
    else:
        authority = create_request_authority(
            request_text,
            owner=owner,
            session_id=session_id,
            workspace=workspace,
            history=history,
            policy=policy,
            client_runtime_context=client_runtime_context,
            active_document=active_document,
            image_attachment=image_attachment,
            capabilities=capabilities,
        )

    limits = execution_limits_for_admission(
        admission, None, browser_tools=frozenset(),
    )
    return authority.restrict(policy, disabled_tools=limits.disabled_tools)
