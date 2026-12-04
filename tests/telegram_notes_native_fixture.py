"""Native app with an inert, one-operation Notes stream and guarded Bot API."""
import os
from pathlib import Path

from tests.telegram_cross_client_native_fixture import app
from src import agent_runs, turn_service
from src.agent_tool_events import approval_requested_event, tool_event_frame
from src.tool_approvals import active_tool_approval_store
from src.tool_capabilities import capabilities_for_action

QUESTION = "List my fixture notes"
ANSWER = "The approved fixture result stays inside Mnerys."
PRIVATE_OUTPUT = "Inert note output must never be delivered to Telegram"
CONTENT = '{"action":"list"}'


async def fixture_notes_stream(_url, _model, _messages, **options):
    authority = options["request_authority"]
    exact = options.get("exact_approval")
    if exact is None:
        pending = active_tool_approval_store(app.state.tool_approval_store).create(
            owner=authority.owner, session_id=authority.session_id,
            origin_run_id=agent_runs.get_run_id(authority.session_id),
            tool_name="manage_notes", content=CONTENT, workspace=None,
            request_text=QUESTION, continuation_query=QUESTION,
            external_untrusted_context_seen=True,
            capabilities=capabilities_for_action("manage_notes", CONTENT),
            selected_tools={"manage_notes"}, request_authority=authority,
        )
        yield approval_requested_event(pending)
        yield tool_event_frame({
            "type": "tool_output", "tool": "manage_notes", "round": 1,
            "exit_code": None, "output": "Review pending",
        }, result={"ask_user": pending.public_payload()})
    else:
        assert exact.allow_remaining_actions is False and authority.grants == ()
        claim = dict(owner=authority.owner, session_id=authority.session_id, tool_name="manage_notes",
                     content=CONTENT, workspace=None)
        assert exact.claim(**claim) and not exact.claim(**claim)
        # A file append is our sole inert effect; it is outside the conversation.
        with Path(os.environ["MNERYS_TEST_NOTES_EFFECTS"]).open("a", encoding="utf-8") as result:
            result.write("one sealed fixture read\n")
        yield tool_event_frame({"type": "tool_start", "tool": "manage_notes", "round": 1})
        yield tool_event_frame({"type": "tool_output", "tool": "manage_notes", "round": 1,
                                "exit_code": 0, "output": PRIVATE_OUTPUT})
        yield 'data: {"delta":"' + ANSWER + '"}\n\n'
    yield "data: [DONE]\n\n"


turn_service.stream_agent_loop = fixture_notes_stream
