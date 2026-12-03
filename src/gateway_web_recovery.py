"""Durable projections of admitted Web streams. No authority is restored."""
from contextlib import aclosing, contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import logging
from uuid import uuid4

from src.agent_tool_events import observe_tool_events
from src.tool_approvals import observe_approval_proposals

logger = logging.getLogger(__name__)
_active_web_journal = ContextVar("active_web_recovery_journal", default=None)


@contextmanager
def _bind_web_journal(journal):
    token = _active_web_journal.set(journal)
    try:
        yield
    finally:
        _active_web_journal.reset(token)


def web_output_journal(session, owner):
    """A nested write can only refer to the same admitted lifetime."""
    journal = _active_web_journal.get()
    if journal and not journal.terminal and (
        owner, getattr(session, "id", None), getattr(session, "incarnation_id", None),
    ) == (journal.owner, journal.session_id, journal.incarnation_id):
        return journal
    return None


class WebRunJournal:
    def __init__(self, records, *, owner, session_id, incarnation_id):
        self.records = records
        self.owner, self.session_id, self.incarnation_id = owner, session_id, incarnation_id
        self.turn_id = uuid4().hex
        self.approval_id = None
        self.terminal = False
        self.failed = False
        self._saved_receipts: set[str] = set()
        records.open_turn(owner=owner, session_id=session_id, incarnation_id=incarnation_id,
                          turn_id=self.turn_id, policy_version="web-recovery-v1")

    def _append(self, kind, payload):
        self.records.append_web_event(turn_id=self.turn_id, owner=self.owner, kind=kind, payload=payload)

    def _tool(self, event):
        if not self.terminal and event.type != "tool.progress":
            self._append(event.type, {"tool": event.tool, "round": event.round, "exit_code": event.exit_code})

    def _proposal(self, pending, _superseded):
        if pending.owner != self.owner.strip().casefold() or pending.session_id != self.session_id:
            return  # Nested runs cannot contribute another session's seal.
        self.records.record_approval(
            approval_id=pending.approval_id, owner=self.owner, session_id=self.session_id,
            incarnation_id=self.incarnation_id, turn_id=self.turn_id,
            tool_name=pending.tool_name, operation_digest=pending.digest,
            resource_identity=None, effective_authority=None,
            expires_at=datetime.fromtimestamp(pending.expires_at, tz=timezone.utc),
            web_projection=True,
        )
        self.approval_id = pending.approval_id

    def observe_saved_assistant(self, receipt: str) -> None:
        # Multiple different receipts in a single run are ambiguous.
        if not self.terminal and len(self._saved_receipts) < 2:
            self._saved_receipts.add(receipt)

    def _finish(self, status, kind, payload):
        if not self.terminal:
            self.records.finalize_with_event(turn_id=self.turn_id, owner=self.owner,
                                             status=status, kind=kind, payload=payload)
            self.terminal = True

    def drained(self, status):
        """Covers cancellation before the wrapped generator starts."""
        try:
            if status == "stopped":
                self._finish("cancelled", "turn.cancelled", {"effects": "unknown"})
            else:
                self._finish("failed", "turn.failed", {
                    "code": "incomplete_stream", "effects": "unknown", "retryable": False,
                })
        except Exception:
            logger.warning("Could not persist Web terminal; restart reconciliation remains available")

    async def wrap(self, stream):
        with _bind_web_journal(self), observe_tool_events(self._tool), observe_approval_proposals(self._proposal):
            async with aclosing(stream):
                async for frame in stream:
                    if frame.startswith("event: error"):
                        self.failed = True
                    if frame.strip() == "data: [DONE]":
                        if self.failed:
                            self._finish("failed", "turn.failed", {
                                "code": "stream_error", "effects": "unknown", "retryable": False,
                            })
                        elif self.approval_id:
                            self._finish("awaiting_approval", "turn.awaiting_approval",
                                         {"approval_id": self.approval_id})
                        else:
                            payload = {}
                            if len(self._saved_receipts) == 1:
                                payload["assistant_receipt"] = next(iter(self._saved_receipts))
                            self._finish("completed", "turn.completed", payload)
                    yield frame


class SharedWebTextJournal:
    """Record only visible events from the post-persistence strict text stream."""

    def __init__(self, records, *, owner: str, session_id: str, incarnation_id: str):
        self.records = records
        self.owner = owner
        self.turn_id = uuid4().hex
        self.finished = False
        self.final_seen = False
        records.open_turn(
            owner=owner, session_id=session_id, incarnation_id=incarnation_id,
            turn_id=self.turn_id, policy_version="web-strict-text-v1", reject_existing=True,
        )

    def _finish(self, status: str, kind: str) -> None:
        if self.finished:
            return
        try:
            self.records.finalize_with_event(
                turn_id=self.turn_id, owner=self.owner, status=status, kind=kind, payload={},
            )
            self.finished = True
        except Exception:
            logger.warning("Could not settle the shared Web text record")

    def drained(self, status: str) -> None:
        # Also invoked if a replacement cancelled the task before its first
        # instruction. Never infer a completed turn from the drain alone.
        if status == "stopped":
            self._finish("cancelled", "turn.cancelled")
        else:
            self._finish("interrupted", "turn.failed")

    async def wrap(self, events):
        async with aclosing(events) as source:
            async for event in source:
                if event.type in {"message.delta", "message.final"} and not self.finished:
                    # The input is the strict composer stream after the
                    # original writer has confirmed its assistant receipt.
                    # Never project receipts, tool metadata, or reasoning.
                    text = event.payload.get("text")
                    if isinstance(text, str):
                        try:
                            self.records.append_event(
                                turn_id=self.turn_id, owner=self.owner, sequence=event.sequence,
                                kind=event.type, payload={"text": text},
                            )
                            self.final_seen |= event.type == "message.final"
                        except Exception:
                            logger.warning("Could not store the shared Web text event")
                elif event.type == "turn.completed" and self.final_seen:
                    self._finish("completed", "turn.completed")
                elif event.type == "turn.failed":
                    self._finish("failed", "turn.failed")
                elif event.type == "turn.cancelled":
                    self._finish("cancelled", "turn.cancelled")
                yield event
