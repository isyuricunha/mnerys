import json
from types import SimpleNamespace

import pytest

from core.models import ChatMessage, Session
from routes.chat_helpers import add_user_message, auto_name_session, run_post_response_tasks
from services.memory.memory_extractor import extract_and_store, update_persona_memory
from services.memory.skill_extractor import maybe_extract_skill
from src.context_compactor import maybe_compact
from src.private_profile_lineage import PRIVATE_PROFILE_LINEAGE, has_private_profile_lineage
from src.session_message_preparation import prepare_session_message


def test_profile_lineage_survives_turn_switch_original_deletion_and_fork():
    sess = Session("chat", "Chat", "https://model.example/v1", "model")
    handler = SimpleNamespace(update_session_name_if_needed=lambda *_: None)
    sess.add_message(ChatMessage("user", "Before profiling"))
    add_user_message(sess, handler, SimpleNamespace(
        attachment_meta=None, user_content="Choose a profile", text_for_context="Choose a profile",
    ), profile_scoped=True)
    sess.add_message(ChatMessage("assistant", "private output"))
    sess.add_message(ChatMessage("user", "Now opt out"))
    sess.add_message(ChatMessage("assistant", "Answer derived from private output"))
    del sess.history[1:3]
    assert has_private_profile_lineage(sess.history)
    assert not has_private_profile_lineage(sess.history[:1])

    # History serialization and forking preserve only a boolean, not private
    # context documents, a bank identifier or a new permission.
    fork = Session("fork", "Chat", sess.endpoint_url, sess.model)
    for msg in sess.history:
        entry = prepare_session_message(msg.role, msg.content, msg.metadata)
        metadata = json.loads(entry.metadata_json) if entry.metadata_json else None
        fork.add_message(ChatMessage(entry.role, entry.content, metadata))
    assert fork.history[-1].metadata == {PRIVATE_PROFILE_LINEAGE: True}
    assert "Answer derived" in repr(fork.get_context_messages())
    assert has_private_profile_lineage(fork.history)


@pytest.mark.asyncio
async def test_late_extractors_cannot_send_profile_derivatives_to_auxiliary_model(monkeypatch):
    sess = Session("chat", "Chat", "https://model.example/v1", "model", owner="alice")
    sess.add_message(ChatMessage("user", "Choose a profile", {PRIVATE_PROFILE_LINEAGE: True}))
    sess.add_message(ChatMessage("assistant", "private output " * 500))
    sess.add_message(ChatMessage("user", "Now opt out " * 50))
    sess.add_message(ChatMessage("assistant", "Derived private output " * 500))
    calls = []

    async def record_leak(*args, **kwargs):
        calls.append((args, kwargs))
        return "[]"

    monkeypatch.setattr("src.llm_core.llm_call_async", record_leak)
    monkeypatch.setattr("src.context_compactor.llm_call_async", record_leak)
    preset = SimpleNamespace(presets={})
    memory = object()
    await extract_and_store(sess, memory, None, sess.endpoint_url, sess.model)
    await update_persona_memory(sess, preset, "Alice", sess.endpoint_url, sess.model)
    await maybe_extract_skill(sess, object(), sess.endpoint_url, sess.model, {}, 3, 8)
    await auto_name_session(object(), sess)
    queued = []
    monkeypatch.setattr("routes.chat_helpers._spawn_bg", queued.append)
    webhook = []
    run_post_response_tasks(
        sess, object(), sess.id, "Current request", "Visible reply", None, {}, memory, None,
        SimpleNamespace(fire_and_forget=lambda *args: webhook.append(args)),
        character_name="Alice", agent_rounds=3, agent_tool_calls=8,
        skills_manager=object(), preset_manager=preset, owner="alice",
    )
    assert queued == []
    assert webhook[0][1]["response"] == "Visible reply"
    output, _, trimmed = await maybe_compact(
        sess, sess.endpoint_url, sess.model, sess.get_context_messages(), context_length=2048,
    )
    assert trimmed and len(output) < len(sess.history)
    assert len(sess.history) == 4  # Trimming the request did not rewrite the transcript.
    assert calls == []


def test_profiled_user_append_fails_closed_when_storage_rejects_it(monkeypatch):
    from core import models

    sess = Session("chat", "Chat", "https://model.example/v1", "model")
    manager = SimpleNamespace(sessions={sess.id: sess}, _persist_message=lambda *_: False)
    monkeypatch.setattr(models, "_SESSION_MANAGER_INSTANCE", manager)
    with pytest.raises(RuntimeError, match="private-profile transcript"):
        add_user_message(sess, object(), SimpleNamespace(
            attachment_meta=None, user_content="Use profile", text_for_context="Use profile",
        ), profile_scoped=True)
    assert sess.history == []
    assert sess.message_count == 0


def test_client_message_metadata_cannot_forge_profile_lineage():
    from src.tool_approval_scopes import sanitize_client_message_metadata

    assert sanitize_client_message_metadata({
        PRIVATE_PROFILE_LINEAGE: True,
        "user_custom_metadata": "retained",
    }) == {"user_custom_metadata": "retained"}


def test_opted_in_synthetic_tracing_still_excludes_private_history(monkeypatch, tmp_path):
    from routes import chat_helpers

    monkeypatch.setattr(chat_helpers, "_sft_trace_capture_enabled", lambda _: True)
    monkeypatch.setenv(chat_helpers._SFT_TRACE_DIR_ENV, str(tmp_path))
    sess = Session("chat", "Chat", "https://model.example/v1", "model", owner="alice")
    sess.add_message(ChatMessage("user", "A synthetic request", {PRIVATE_PROFILE_LINEAGE: True}))
    chat_helpers._append_sft_trace_record(
        owner=sess.owner, session_id=sess.id, sess=sess, assistant_content="private output",
        metadata={},
    )
    assert list(tmp_path.iterdir()) == []
