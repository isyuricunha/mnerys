"""M2.1 internal decision boundary for admitted, interactive tool approvals.

The transport authenticates the human request before this call. The Gateway
rechecks the admitted owner/session and delegates destructive, one-use
consumption to the existing sealed in-memory ToolApprovalStore. This is not
durable approval persistence or a remote approval API.
"""

import logging
from dataclasses import dataclass
import time
from typing import Any
from src.agent_core_events import CoreApprovalEvent
from src.gateway_admission import AdmittedSession, AdmissionDenied, require_admitted_session
from src.tool_approval_scopes import (
    ALLOW_ONCE_APPROVAL_DECISION,
    ALWAYS_ALLOW_APPROVAL_DECISION,
    VALID_APPROVAL_DECISIONS,
)
from src.tool_approvals import ExactToolApproval, PendingToolApproval, ToolApprovalStore

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ToolApprovalDecision:
    """Server-only continuation state, never a response payload or grant."""

    decision: str
    pending: PendingToolApproval
    exact: ExactToolApproval | None
    saved_rule: Any | None = None

    @property
    def event(self) -> CoreApprovalEvent:
        """Observation of the already-consumed decision, not a new grant."""
        return CoreApprovalEvent(
            "approval.decided", self.pending.approval_id, self.decision,
        )

    @property
    def tainted(self) -> bool:
        return bool(self.pending.external_untrusted_context_seen)


def consume_admitted_tool_approval(
    admission: AdmittedSession,
    approval_id: Any,
    decision: Any,
    *,
    plan_mode: bool,
    internal_tool_request: bool,
    store: ToolApprovalStore,
    records: Any = None,
    session: Any = None,
    telegram_decision: Any = None,
) -> ToolApprovalDecision:
    """Validate and consume an existing sealed action for one admitted session.

    A failed check must not consume another owner's pending approval. The
    store owns the atomic destructive consumption; the Gateway never
    reconstructs a sealed action or treats an approval as new model/tool
    authorization. With ``records`` (a SqlTurnRecords) and the owning
    ``session``, the sealed decision is durably recorded after consumption
    against the original owner, session, turn, tool, operation digest and
    resource identity; recording is best-effort audit and never retries or
    unbinds the in-memory decision.
    """
    pending, normalized_decision = inspect_admitted_tool_approval(
        admission, approval_id, decision, plan_mode=plan_mode,
        internal_tool_request=internal_tool_request, store=store,
        session=session, telegram_decision=telegram_decision,
    )
    session_id = require_admitted_session(admission)
    owner = admission.principal.owner_id

    exact = store.consume(
        approval_id,
        decision=normalized_decision,
        owner=owner,
        session_id=session_id,
    )
    if normalized_decision != "deny" and exact is None:
        raise AdmissionDenied(409, "This tool approval could not be consumed.")

    settle = getattr(records, "settle_web_approval", None)
    durable_projection_settled = False
    if callable(settle) and session is not None:
        from sqlalchemy.exc import SQLAlchemyError
        from src.gateway_turn_records import TurnRecordError

        try:
            settled = settle(owner=owner, session_id=session_id,
                             incarnation_id=getattr(session, "incarnation_id", "") or "",
                             pending=pending, decision=normalized_decision)
        except TurnRecordError as exc:
            raise AdmissionDenied(409, "This approval is no longer valid for the session.") from exc
        except SQLAlchemyError as exc:
            raise AdmissionDenied(503, "Approval audit unavailable; request a fresh turn.") from exc
        durable_projection_settled = bool(settled)

    # A projected Web settlement must not skip persistence of a separately
    # reviewed, exact-operation always-allow rule. It has already recorded the
    # decision, however; do not try to record it again as a legacy approval.
    if records is not None and exact is not None and not durable_projection_settled:
        from datetime import datetime, timezone

        from src.gateway_turn_records import TurnRecordError

        try:
            incarnation = getattr(session, "incarnation_id", None)
            exact_pending = exact.pending
            records.record_approval(
                approval_id=str(approval_id), owner=owner,
                session_id=session_id,
                incarnation_id=incarnation if isinstance(incarnation, str) else "",
                turn_id=exact_pending.origin_run_id,
                tool_name=exact_pending.tool_name,
                operation_digest=exact_pending.digest,
                resource_identity=exact_pending.document_id or None,
                effective_authority=(
                    f"admitted:{owner}:{session_id}"
                ),
                expires_at=(
                    datetime.fromtimestamp(exact_pending.expires_at, tz=timezone.utc)
                    if exact_pending.expires_at and exact_pending.expires_at > 0 else None
                ),
            )
            records.decide_approval(
                approval_id=str(approval_id), owner=owner,
                decision=normalized_decision,
            )
        except TurnRecordError:
            # The in-memory decision was already consumed; the durable
            # record is an audit trail that must not block execution.
            logger.warning(
                "Durable approval recording failed for %s", approval_id,
                exc_info=True,
            )

    saved_rule = None
    if normalized_decision == ALWAYS_ALLOW_APPROVAL_DECISION and exact is not None:
        # "Always allow this specific rule": persist the narrow, revocable
        # rule for the exact reviewed operation (same tool identity, same
        # input, same effective directory, same capability fingerprint).
        # This never widens request authority or tool policy; it only
        # suppresses the automatic PROMPT for that exact operation, and every
        # other security gate still applies to future executions.
        from src.tool_registry import canonical_name_for_handler
        from src.tool_approval_rules import persist_scoped_rule

        exact_pending = exact.pending
        try:
            saved_rule = persist_scoped_rule(
                owner=owner,
                session_id="",
                tool_name=exact_pending.tool_name,
                canonical_name=(
                    canonical_name_for_handler(exact_pending.tool_name)
                    or exact_pending.tool_name
                ),
                content=exact_pending.content,
                workspace=exact_pending.workspace or "",
                effects=tuple(exact_pending.effects),
                result_integrity=exact_pending.result_integrity,
                origin_approval_id=str(approval_id),
                session_scoped=False,
            )
            logger.info(
                "Saved always-allow rule %s for %s (owner=%s)",
                saved_rule.rule_id, exact_pending.tool_name, owner,
            )
        except ValueError as exc:
            # Persisting the rule failed: the immediate sealed action already
            # ran under the task scope, but nothing was saved. Truthful log;
            # never silently widen or fabricate a saved rule.
            logger.warning("Always-allow rule persistence refused: %s", exc)
    return ToolApprovalDecision(normalized_decision, pending, exact, saved_rule)


def _require_telegram_approval_boundary(
    admission: AdmittedSession, session: Any, approval_id: Any, decision: Any, proof: Any,
) -> None:
    from src.telegram_approval_cards import require_exact_telegram_decision

    require_exact_telegram_decision(proof)
    if (
        admission.principal.credential_kind != "telegram"
        or proof.owner != admission.principal.owner_id or proof.session_id != admission.session_id
        or getattr(session, "id", None) != proof.session_id or getattr(session, "owner", None) != proof.owner
        or getattr(session, "incarnation_id", None) != proof.incarnation_id
        or proof.approval_id != approval_id or proof.choice != decision or decision not in {"allow_once", "deny"}
        or proof.expires_at <= time.time()
    ):
        raise AdmissionDenied(403, "Telegram approval is not valid for this exact current action")


def require_telegram_approval_authority(
    admission: AdmittedSession, session: Any, pending: PendingToolApproval, decision: str, proof: Any,
) -> None:
    _require_telegram_approval_boundary(admission, session, pending.approval_id, decision, proof)
    if (
        pending.origin_profile != "notes_v1" or pending.tool_name != "manage_notes"
        or pending.digest != proof.digest or pending.origin_run_id != proof.origin_turn_id
    ):
        raise AdmissionDenied(409, "This is not the original reviewed Notes action")


def inspect_admitted_tool_approval(
    admission: AdmittedSession,
    approval_id: Any,
    decision: Any,
    *,
    plan_mode: bool,
    internal_tool_request: bool,
    store: ToolApprovalStore,
    session: Any = None,
    telegram_decision: Any = None,
) -> tuple[PendingToolApproval, str]:
    """Validate a pending decision without consuming it or issuing a grant.

    Consumption repeats these checks after asynchronous turn preparation.
    The returned record must never be deserialized from client input.
    """
    session_id = require_admitted_session(admission)
    if type(plan_mode) is not bool or type(internal_tool_request) is not bool:
        raise AdmissionDenied(403, "Invalid server tool approval context")
    if internal_tool_request or (admission.principal.delegated and telegram_decision is None):
        raise AdmissionDenied(403, "Tool approvals require an interactive user request")
    if telegram_decision is not None:
        _require_telegram_approval_boundary(admission, session, approval_id, decision, telegram_decision)

    owner = admission.principal.owner_id
    pending = store.peek(approval_id)
    if (
        pending is None
        or not isinstance(pending, PendingToolApproval)
        or pending.owner != str(owner or "").strip().casefold()
        or pending.session_id != session_id
    ):
        raise AdmissionDenied(
            409, "This tool approval is invalid, expired, or belongs to another thread."
        )

    if telegram_decision is not None:
        require_telegram_approval_authority(admission, session, pending, decision, telegram_decision)

    normalized_decision = str(decision or "").strip().lower()
    if normalized_decision not in VALID_APPROVAL_DECISIONS:
        raise AdmissionDenied(400, "Invalid tool approval decision.")
    if plan_mode:
        raise AdmissionDenied(
            409, "Tool approvals cannot be consumed while plan mode is active."
        )

    return pending, normalized_decision
