"""Offline checks for the operator-only live acceptance harness."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

from scripts.dev import live_provider_acceptance as harness


def _split_env():
    return {
        "MNERYS_LIVE_BASE_URL": "https://chat.example/v1",
        "MNERYS_LIVE_MESSAGES_URL": "https://messages.example/v1/messages",
        "MNERYS_LIVE_CHAT_MODEL": "private-chat-model",
        "MNERYS_LIVE_MESSAGES_MODEL": "private-messages-model",
        "MNERYS_LIVE_CHAT_API_KEY": "chat-key-fixture",
        "MNERYS_LIVE_MESSAGES_API_KEY": "messages-key-fixture",
        "MNERYS_LIVE_REQUIRE_INDEPENDENT": "1",
    }


def test_legacy_shared_key_requires_same_origin():
    env = {
        "MNERYS_LIVE_BASE_URL": "https://legacy.example/v1",
        "MNERYS_LIVE_MESSAGES_URL": "https://LEGACY.example:443/v1/messages",
        "MNERYS_LIVE_MODEL": "legacy-model",
        "MNERYS_LIVE_API_KEY": "legacy-key-fixture",
    }
    targets, independent = harness._targets(env)
    assert not independent
    assert [target.key for target in targets] == ["legacy-key-fixture"] * 2
    env["MNERYS_LIVE_MESSAGES_URL"] = "https://legacy.example:8443/v1/messages"
    with pytest.raises(ValueError, match="missing MNERYS_LIVE_CHAT_MODEL"):
        harness._targets(env)


@pytest.mark.parametrize(("updates", "error"), [
    ({"MNERYS_LIVE_MESSAGES_API_KEY": "", "MNERYS_LIVE_API_KEY": "legacy"},
     "missing MNERYS_LIVE_MESSAGES_API_KEY"),
    ({"MNERYS_LIVE_MESSAGES_API_KEY": "chat-key-fixture"}, "separate API keys"),
    ({"MNERYS_LIVE_MESSAGES_URL": "https://CHAT.example.:8443/v1/messages"},
     "different provider hosts"),
    ({"MNERYS_LIVE_BASE_URL": "http://chat.example/v1"}, "HTTPS endpoint"),
    ({"MNERYS_LIVE_BASE_URL": "https://user:secret@chat.example/v1"}, "HTTPS endpoint"),
    ({"MNERYS_LIVE_BASE_URL": "https://chat.example/v1?token=fixture"}, "HTTPS endpoint"),
    ({"MNERYS_LIVE_BASE_URL": "https://chat.example/v1#token"}, "HTTPS endpoint"),
    ({"MNERYS_LIVE_MESSAGES_URL": "https://messages.example/v1"}, "must end in /messages"),
])
def test_invalid_setup_fails_before_invoking_models(updates, error):
    env = {**_split_env(), **updates}
    with pytest.raises(ValueError, match=error):
        harness._targets(env)


def test_each_call_sends_only_its_own_endpoint_model_and_key(monkeypatch, tmp_path):
    from src import agent_loop

    sent = []
    async def stream(url, model, messages, *, headers, **kwargs):
        sent.append((url, model, headers["Authorization"]))
        yield 'data: {"type":"final_response","content":"fixture passed"}'
        yield 'data: [DONE]'

    monkeypatch.setattr(agent_loop, "stream_agent_loop", stream)
    targets, independent = harness._targets(_split_env())
    assert independent
    for target in targets:
        result = harness._collect(target, "synthetic prompt", workspace=str(tmp_path))
        assert result["done"] and result["final_response"] == "fixture passed"
        assert target.key not in repr(target)
    assert sent == [
        ("https://chat.example/v1", "private-chat-model", "Bearer chat-key-fixture"),
        ("https://messages.example/v1/messages", "private-messages-model",
         "Bearer messages-key-fixture"),
    ]


def test_matrix_scopes_workspace_and_reports_only_safe_evidence(monkeypatch, tmp_path):
    targets, independent = harness._targets(_split_env())
    paths = []
    def run(target, workspace, *args):
        paths.append(Path(workspace))
        assert Path(workspace).parent == tmp_path
        if args and target is targets[1]:
            raise ValueError(target.key)
        return {
            "done": True, "tool_starts": [{"tool": "read_file", "round": 1}],
            "outputs": [{"tool": target.key, "prefix": target.url}],
            "final_prefix": target.model, "errors": [target.key],
        }

    monkeypatch.setattr(harness, "_advertised_canonical_names", lambda: ["Read"])
    for name in ("_family_report", "_attended_edit", "_attended_patch"):
        monkeypatch.setattr(harness, name, run)
    matrix = harness._run_matrix(targets, independent, tmp_path)
    assert len(set(paths)) == 6 and all(not path.exists() for path in paths)
    row = matrix["protocol_families"][0]
    assert row["done"] and row["errors"] == 1
    assert row["tool_starts"] == [{"tool": "read_file", "round": 1}]
    assert matrix["attended_patch"][1]["harness_error"]
    serialized = json.dumps(matrix)
    for target in targets:
        assert all(private not in serialized for private in (target.model, target.url, target.key))


def test_runner_refuses_unconfigured_live_invocation_without_importing_runtime():
    result = subprocess.run(
        [sys.executable, str(Path(harness.__file__).resolve())],
        env={"MNERYS_LIVE_ACCEPTANCE": "1", "MNERYS_LIVE_BASE_URL": "https://hidden.example/v1"},
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 2 and "LIVE-BLOCKED" in result.stdout
    assert "MNERYS_LIVE_MESSAGES_URL" in result.stdout
    assert "hidden.example" not in result.stdout and not result.stderr


@pytest.mark.parametrize(("tool", "payload", "expected", "result"), [
    ("edit_file", '{"file_path":"/fixture/file","old_string":"old","new_string":"new"}',
     {"path": "/fixture/file", "old_string": "old", "new_string": "new"}, True),
    ("edit_file", '{"path":"/fixture/other","old_string":"old","new_string":"new"}',
     {"path": "/fixture/file", "old_string": "old", "new_string": "new"}, False),
    ("edit_file", '{"path":"/fixture/file","old_string":"old","new_string":"new","replace_all":true}',
     {"path": "/fixture/file", "old_string": "old", "new_string": "new"}, False),
    ("apply_patch", '{"patch":"expected patch"}', "expected patch", True),
    ("apply_patch", '{"patch":"expected patch","patch_text":"different patch"}',
     "expected patch", False),
    ("bash", "printf rejected", "printf rejected", False),
])
def test_approval_only_matches_the_exact_fixture_operation(tool, payload, expected, result):
    from types import SimpleNamespace

    pending = SimpleNamespace(
        owner="live-acceptance", session_id="live-case", workspace="/fixture",
        tool_name=tool, content=payload,
    )
    assert harness._matches_approval(
        pending, workspace="/fixture", session_id="live-case", tool=tool, expected=expected,
    ) is result
    assert not harness._matches_approval(
        pending, workspace="/fixture", session_id="another-session", tool=tool, expected=expected,
    )


def test_disposable_run_does_not_inherit_database(monkeypatch, capsys):
    import logging
    import os

    for name, value in _split_env().items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("MNERYS_LIVE_ACCEPTANCE", "1")
    monkeypatch.setenv("DATABASE_URL", "postgresql://fixtures.example/not-for-acceptance")
    monkeypatch.setenv("ODYSSEUS_DATA_DIR", "/fixture-not-for-acceptance")
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setattr(logging, "disable", lambda level: None)
    observed = []

    def matrix(targets, independent, root):
        assert "DATABASE_URL" not in os.environ
        assert os.environ["AUTH_ENABLED"] == "false"
        data = Path(os.environ["ODYSSEUS_DATA_DIR"])
        assert data.parent == Path(root) and data.is_dir()
        observed.append(data)
        return {"protocol_families": [], "attended_edit": [], "attended_patch": []}

    monkeypatch.setattr(harness, "_run_matrix", matrix)
    assert harness.main() == 0
    assert len(observed) == 1 and not observed[0].exists()
    assert "fixtures.example" not in capsys.readouterr().out
