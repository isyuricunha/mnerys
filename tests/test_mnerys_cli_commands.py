"""M3 CLI command behavior: profiles, credentials, errors and streaming.

Uses an httpx MockTransport for the Gateway protocol; the live-process
acceptance against a real uvicorn server lives in
test_mnerys_cli_live_gateway.py.
"""

import json

import httpx
import pytest
from mnerys_cli import commands
from mnerys_cli.client import GatewayClient
from mnerys_cli.config import load_profiles, profile_paths, save_profile
from mnerys_cli.errors import AuthError, ConfigError, MnerysCliError


def _transport(handler):
    return httpx.MockTransport(handler)


def _ok_json(data: dict, status: int = 200) -> httpx.Response:
    return httpx.Response(
        status, json=data,
        headers={"content-type": "application/json"},
    )


def _sse(items: list[dict]) -> httpx.Response:
    body = "".join(
        f"data: {json.dumps(item, separators=(',', ':'))}\n\n" for item in items
    ) + "data: [DONE]\n\n"
    return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})


def test_client_rejects_invalid_endpoints():
    with pytest.raises(MnerysCliError, match="http"):
        GatewayClient("example.com", "t")


def test_client_maps_401_to_auth_error():
    def handler(request):
        return _ok_json({"detail": "rejected"}, status=401)

    client = GatewayClient("http://gateway.test", "bad", transport=_transport(handler))
    with pytest.raises(AuthError):
        client.models()
    client.close()


def test_client_parses_the_sse_stream_and_marks_done():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return _sse([
            {"sequence": 1, "kind": "message.delta", "payload": {"text": "Olá "}},
            {"sequence": 2, "kind": "message.delta", "payload": {"text": "mundo"}},
            {"sequence": 3, "kind": "turn.completed", "payload": {}},
        ])

    client = GatewayClient("http://gateway.test", "t", transport=_transport(handler))
    items = client.turn_events("abc", after_seq=0)
    assert [item["kind"] for item in items] == [
        "message.delta", "message.delta", "turn.completed",
    ]
    assert items[0]["payload"]["text"] == "Olá "
    client.close()


def test_profile_and_credentials_are_stored_restrictively(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    save_profile("default", "https://gateway.example.com", "secret-token")
    root = profile_paths()[0].parent
    profiles_file = root / "profiles.json"
    assert profiles_file.is_file()
    assert (profiles_file.stat().st_mode & 0o777) == 0o600
    token_file = next((root / "credentials" / "v2").glob("*.token"))
    assert token_file.read_text(encoding="utf-8") == "secret-token"
    assert (token_file.stat().st_mode & 0o777) == 0o600
    data = load_profiles()
    assert data["active"] == "default"
    assert data["profiles"]["default"]["endpoint"] == "https://gateway.example.com"


def test_credentials_are_not_contaminated_by_profile_json(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    save_profile("default", "https://gateway.example.com", "hunter2")
    raw = (tmp_path / "cfg" / "mnerys" / "profiles.json").read_text(encoding="utf-8")
    assert "hunter2" not in raw


def test_resolve_endpoint_prefers_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    save_profile("default", "https://gateway.example.com", None)
    monkeypatch.setenv("MNERYS_ENDPOINT", "http://127.0.0.1:7021")
    monkeypatch.setenv("MNERYS_TOKEN", "env-token")
    endpoint, token = commands._client_for.__globals__[
        "resolve_endpoint"
    ](load_profiles(), None)
    assert endpoint == "http://127.0.0.1:7021"
    assert token == "env-token"


def test_missing_profile_is_a_config_error(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "empty"))
    monkeypatch.delenv("MNERYS_ENDPOINT", raising=False)
    monkeypatch.delenv("MNERYS_TOKEN", raising=False)
    with pytest.raises(ConfigError, match="connect"):
        commands._client_for.__globals__["resolve_endpoint"](load_profiles(), None)


def test_chat_streams_text_until_completed(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    endpoints: list[str] = []

    def handler(request):
        endpoints.append(request.url.path)
        if request.url.path == "/api/v1/sessions":
            return _ok_json({"sessions": [{"id": "s1", "name": "n"}]})
        if request.url.path == "/api/v1/turns":
            return _ok_json({"turn_id": "t1", "session_id": "s1", "status": "running"}, status=201)
        if request.url.path == "/api/v1/turns/t1/events":
            return _sse([
                {"sequence": 1, "kind": "message.delta", "payload": {"text": "4"}},
                {"sequence": 2, "kind": "turn.completed", "payload": {}},
            ])
        return _ok_json({}, status=404)

    save_profile("default", "http://gateway.test", "t")
    monkeypatch.setattr(
        "mnerys_cli.commands.GatewayClient",
        lambda *a, **k: GatewayClient(*a, transport=_transport(handler), **{x: k[x] for x in k if x != "transport"}),
    )
    args = _args(chat=True, message="2+2", session="s1", profile=None, mode="chat",
                 idempotency_key=None, json=False)
    assert commands.cmd_chat(args) == 0
    out = capsys.readouterr().out
    assert "4" in out
    assert any(p == "/api/v1/turns" for p in endpoints)


def _args(**overrides):
    import argparse
    namespace = argparse.Namespace()
    for key, value in overrides.items():
        setattr(namespace, key, value)
    return namespace

def test_reconfigured_anonymous_profile_never_reuses_previous_credential(tmp_path, monkeypatch):
    from mnerys_cli.config import resolve_endpoint

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.delenv("MNERYS_ENDPOINT", raising=False)
    monkeypatch.delenv("MNERYS_TOKEN", raising=False)
    save_profile("work", "https://original.invalid", "synthetic-original")
    save_profile("other", "https://other.invalid", "synthetic-other")
    save_profile("work", "https://replacement.invalid", None)

    fresh = load_profiles()
    assert resolve_endpoint(fresh, "work") == ("https://replacement.invalid", None)
    assert resolve_endpoint(fresh, "other") == ("https://other.invalid", "synthetic-other")


@pytest.mark.parametrize("broken", ["missing", "empty", "invalid-pointer"])
def test_managed_profile_requires_its_configured_credential(
    tmp_path, monkeypatch, capsys, broken,
):
    from mnerys_cli.cli import main

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.delenv("MNERYS_ENDPOINT", raising=False)
    monkeypatch.delenv("MNERYS_TOKEN", raising=False)
    save_profile("work", "https://work.invalid", "work-fixture")
    save_profile("other", "https://other.invalid", "other-fixture")
    metadata, creds = profile_paths()
    saved = load_profiles()
    entry = saved["profiles"]["work"]
    path = creds / "v2" / (entry["credential_id"] + ".token")
    if broken == "missing":
        path.unlink()
    elif broken == "empty":
        path.write_text("  ", encoding="utf-8")
    else:
        entry["credential_id"] = "invalid-fixture-id"
        metadata.write_text(json.dumps(saved), encoding="utf-8")
    requests = []

    def receive(request):
        requests.append((request.url.host, request.headers.get("authorization")))
        return _ok_json({"models": []})

    monkeypatch.setattr(commands, "GatewayClient", lambda endpoint, token, **kw: GatewayClient(
        endpoint, token, transport=_transport(receive), **kw,
    ))
    assert main(["models", "--profile", "work"]) == 3
    assert requests == []
    output = capsys.readouterr()
    assert "reconnect" in output.err
    assert "invalid-fixture-id" not in output.err and "work-fixture" not in output.err
    assert main(["models", "--profile", "other"]) == 0
    monkeypatch.setenv("MNERYS_TOKEN", "override-fixture")
    assert main(["models", "--profile", "work"]) == 0
    assert requests == [
        ("other.invalid", "Bearer other-fixture"),
        ("work.invalid", "Bearer override-fixture"),
    ]


def test_profile_write_failure_preserves_old_binding_and_cleans_candidate(tmp_path, monkeypatch):
    from mnerys_cli import config

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.delenv("MNERYS_ENDPOINT", raising=False)
    monkeypatch.delenv("MNERYS_TOKEN", raising=False)
    save_profile("work", "https://original.invalid", "old-fixture")
    original = load_profiles()
    files = set((config.config_dir() / "credentials" / "v2").iterdir())
    replace = config.os.replace

    def fail_metadata(source, destination):
        if destination.name == config.PROFILES_FILE:
            raise OSError("simulated replacement failure")
        return replace(source, destination)

    monkeypatch.setattr(config.os, "replace", fail_metadata)
    with pytest.raises(ConfigError, match="old profile was kept"):
        save_profile("work", "https://replacement.invalid", "new-fixture")
    assert load_profiles() == original
    assert config.resolve_endpoint(original, "work") == ("https://original.invalid", "old-fixture")
    assert set((config.config_dir() / "credentials" / "v2").iterdir()) == files


def test_profile_lock_open_failure_preserves_old_binding(tmp_path, monkeypatch):
    from mnerys_cli import config

    save_profile("work", "https://original.invalid", "old-fixture", root=tmp_path)
    original = load_profiles(tmp_path)
    files = set((tmp_path / "credentials" / "v2").iterdir())
    open_file = config.os.open

    def fail_lock_open(path, *args, **kwargs):
        if str(path) == str(tmp_path / config.PROFILES_LOCK):
            raise PermissionError("internal fixture path")
        return open_file(path, *args, **kwargs)

    monkeypatch.setattr(config.os, "open", fail_lock_open)
    with pytest.raises(ConfigError, match="Could not open the Mnerys profile writer lock"):
        save_profile("work", "https://replacement.invalid", "new-fixture", root=tmp_path)
    assert load_profiles(tmp_path) == original
    assert set((tmp_path / "credentials" / "v2").iterdir()) == files


def test_reader_using_retired_profile_snapshot_does_not_mix_bindings(tmp_path, monkeypatch):
    from mnerys_cli import config

    monkeypatch.setattr(config, "config_dir", lambda: tmp_path)
    monkeypatch.delenv("MNERYS_ENDPOINT", raising=False)
    monkeypatch.delenv("MNERYS_TOKEN", raising=False)
    save_profile("work", "https://old.invalid", "old-fixture")
    old_snapshot = load_profiles()
    save_profile("work", "https://new.invalid", "new-fixture")

    with pytest.raises(ConfigError, match="saved profile credential is missing"):
        config.resolve_endpoint(old_snapshot, "work")
    assert config.resolve_endpoint(load_profiles(), "work") == ("https://new.invalid", "new-fixture")


def test_legacy_profile_reconnects_without_reusing_legacy_token(tmp_path, monkeypatch):
    from mnerys_cli import config

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.delenv("MNERYS_ENDPOINT", raising=False)
    monkeypatch.delenv("MNERYS_TOKEN", raising=False)
    metadata, creds = config.profile_paths()
    metadata.write_text(json.dumps({"active": "work", "profiles": {
        "work": {"endpoint": "https://original.invalid"},
    }}))
    (creds / "work.token").write_text("legacy-fixture")
    assert config.resolve_endpoint(load_profiles(), None) == ("https://original.invalid", "legacy-fixture")
    save_profile("work", "https://new.invalid", "fresh-fixture")
    assert config.resolve_endpoint(load_profiles(), None) == ("https://new.invalid", "fresh-fixture")
    save_profile("work", "https://new.invalid", None)
    assert config.resolve_endpoint(load_profiles(), None) == ("https://new.invalid", None)


def test_new_profile_spelling_does_not_alias_another_credential(tmp_path, monkeypatch):
    from mnerys_cli import config

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.delenv("MNERYS_ENDPOINT", raising=False)
    monkeypatch.delenv("MNERYS_TOKEN", raising=False)
    save_profile("test/work", "https://first.invalid", "first-fixture")
    save_profile("test_work", "https://second.invalid", "second-fixture")
    reread = load_profiles()
    assert config.resolve_endpoint(reread, "test/work") == ("https://first.invalid", "first-fixture")
    assert config.resolve_endpoint(reread, "test_work") == ("https://second.invalid", "second-fixture")


@pytest.mark.parametrize("status,body,exit_code", [
    (200, {"models": []}, 0),
    (200, {"healthy": True}, 1),
    (302, {"models": []}, 1),
    (401, {"detail": "fixture-body-must-not-be-printed"}, 4),
])
def test_connect_verify_checks_v1_before_replacing_profile(
    tmp_path, monkeypatch, capsys, status, body, exit_code,
):
    from mnerys_cli.cli import main
    from mnerys_cli.config import resolve_endpoint

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.delenv("MNERYS_ENDPOINT", raising=False)
    monkeypatch.delenv("MNERYS_TOKEN", raising=False)
    save_profile("work", "https://original.invalid", "old-fixture")
    attempts = []

    def respond(request):
        attempts.append(request)
        return _ok_json(body, status)

    monkeypatch.setattr(commands, "GatewayClient", lambda endpoint, token, **kw: GatewayClient(
        endpoint, token, transport=_transport(respond), **kw,
    ))
    assert main([
        "connect", "--profile", "work", "--verify",
        "--endpoint", "https://replacement.invalid", "--token", "new-fixture",
    ]) == exit_code

    assert len(attempts) == 1
    assert attempts[0].method == "GET"
    assert attempts[0].url.path == "/api/v1/models"
    assert attempts[0].headers["authorization"] == "Bearer new-fixture"
    output = capsys.readouterr()
    assert "new-fixture" not in output.out + output.err
    assert "fixture-body-must-not-be-printed" not in output.err
    if exit_code == 0:
        assert resolve_endpoint(load_profiles(), "work") == ("https://replacement.invalid", "new-fixture")
        assert "no inference run" in output.out
    else:
        assert resolve_endpoint(load_profiles(), "work") == ("https://original.invalid", "old-fixture")


def test_cli_session_history_pages_and_keeps_internal_metadata_out(monkeypatch, capsys, tmp_path):
    from mnerys_cli.cli import main

    monkeypatch.setenv("MNERYS_ENDPOINT", "https://fixture.invalid")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.path == "/api/v1/sessions":
            return _ok_json({"sessions": [{"id": "session-1", "name": "Saved chat", "owner": "private"}]})
        return _ok_json({
            "session": {"id": "session-1", "name": "Saved chat", "model": "fixture", "cwd": "private"},
            "history": [{"role": "user", "content": "Plain chat text", "metadata": {"private": True}}],
            "limit": 10, "offset": 4, "total": 20, "has_more_before": True, "has_more_after": True,
        })
    monkeypatch.setattr(commands, "GatewayClient", lambda endpoint, token, **kwargs: GatewayClient(
        endpoint, token, transport=_transport(respond), **kwargs,
    ))

    assert main(["sessions", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)["sessions"]
    assert listed[0]["id"] == "session-1" and "owner" not in listed[0]
    assert main(["sessions", "show", "session-1", "--limit", "10", "--offset", "4", "--json"]) == 0
    page = json.loads(capsys.readouterr().out)
    assert page["history"] == [{"role": "user", "content": "Plain chat text"}]
    assert "cwd" not in page["session"] and page["has_more_after"] is True
    assert "archived" not in page["session"]  # A legacy omission is not a confirmed active state.
    assert requests[-1].method == "GET" and dict(requests[-1].url.params) == {"limit": "10", "offset": "4"}


@pytest.mark.parametrize("bad_page", [
    {"offset": 0, "has_more_before": False},
    {"limit": 2},
    {"total": 0, "offset": 1, "has_more_before": True, "has_more_after": False},
    {"has_more_before": False},
    {"has_more_after": False},
    {"history": [{"role": "user", "content": "Fixture text"}] * 2},
    {"history": [{"role": "user", "content": "Fixture text"}, None]},
    {"history": [{"role": "user", "content": 42}]},
])
def test_cli_refuses_unconfirmed_history_page_without_output(bad_page, monkeypatch, capsys, tmp_path):
    from mnerys_cli.cli import main

    monkeypatch.setenv("MNERYS_ENDPOINT", "https://fixture.invalid")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    requests = []
    page = {
        "session": {"id": "session-1", "name": "Saved chat"},
        "history": [],
        "limit": 1, "offset": 1, "total": 4, "has_more_before": True, "has_more_after": True,
    }

    def respond(request):
        requests.append(request)
        return _ok_json(page | bad_page)

    monkeypatch.setattr(commands, "GatewayClient", lambda endpoint, token, **kwargs: GatewayClient(
        endpoint, token, transport=_transport(respond), **kwargs,
    ))

    cli_args = ["sessions", "show", "session-1", "--limit", "1", "--offset", "1", "--json"]
    assert main(cli_args) == 1
    output = capsys.readouterr()
    assert output.out == "" and "invalid conversation history" in output.err
    assert len(requests) == 1 and requests[0].method == "GET"


def test_cli_session_history_requires_boolean_archive_status_when_present():
    def respond(request):
        return _ok_json({
            "session": {"id": "session-1", "name": "Saved chat", "archived": "false"},
            "history": [], "offset": 0, "limit": 50, "total": 0,
            "has_more_before": False, "has_more_after": False,
        })

    with GatewayClient("https://fixture.invalid", None, transport=_transport(respond)) as client:
        with pytest.raises(MnerysCliError, match="invalid conversation history"):
            client.session_history("session-1")


@pytest.mark.parametrize("flag", [True, False, None], ids=["archived", "active", "legacy"])
def test_cli_settings_preserves_confirmed_archive_state(flag):
    def respond(request):
        assert request.method == "GET"
        assert request.url.path == "/api/v1/sessions/session-1/settings"
        return _ok_json({"id": "session-1", "revision": 3, "owner": "private", **(
            {"archived": flag} if flag is not None else {}
        )})

    with GatewayClient("https://fixture.invalid", None, transport=_transport(respond)) as client:
        result = client.session_settings("session-1")
    assert result == {"id": "session-1", "revision": 3, **(
        {"archived": flag} if flag is not None else {}
    )}


@pytest.mark.parametrize("flag", [None, 0, 1, "false", [], {}])
def test_cli_settings_rejects_malformed_archive_state(flag):
    def respond(request):
        return _ok_json({"id": "session-1", "revision": 3, "archived": flag})

    with GatewayClient("https://fixture.invalid", None, transport=_transport(respond)) as client:
        with pytest.raises(MnerysCliError, match="invalid conversation settings"):
            client.session_settings("session-1")


@pytest.mark.parametrize("attach", [False, True])
def test_chat_requires_explicit_destination_when_multiple_conversations_exist(
    monkeypatch, tmp_path, capsys, attach,
):
    from mnerys_cli.cli import main

    monkeypatch.delenv("MNERYS_SESSION_ID", raising=False)
    monkeypatch.setenv("MNERYS_ENDPOINT", "https://fixture.invalid")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    requests = []

    def respond(request):
        requests.append(request)
        assert request.method == "GET" and request.url.path == "/api/v1/sessions"
        return _ok_json({"sessions": [{"id": "pinned-unrelated"}, {"id": "other-chat"}]})

    monkeypatch.setattr(commands, "GatewayClient", lambda endpoint, token, **kwargs: GatewayClient(
        endpoint, token, transport=_transport(respond), **kwargs,
    ))
    note = tmp_path / "note.md"
    note.write_text("Mock attachment", encoding="utf-8")
    args = ["--attach", str(note)] if attach else []
    assert main(["chat", *args, "Fake prompt"]) == 2
    assert "Multiple conversations. Use --session ID" in capsys.readouterr().err
    assert len(requests) == 1


@pytest.mark.parametrize("payload", [{}, {"sessions": None}, {"sessions": [{"name": "Missing ID"}]},
                                     {"sessions": [{"id": "same"}, {"id": "same"}]}])
def test_unconfirmed_conversation_list_is_not_used_to_select_or_create(payload):
    with GatewayClient("https://fixture.invalid", None, transport=_transport(
        lambda _request: _ok_json(payload),
    )) as client, pytest.raises(MnerysCliError, match="invalid conversation list"):
        client.sessions()


def test_conversation_link_confirms_only_exact_owner_id_without_creating_or_sending(monkeypatch, capsys, tmp_path):
    from mnerys_cli.cli import main

    monkeypatch.setenv("MNERYS_ENDPOINT", "https://fixture.invalid")
    monkeypatch.setenv("MNERYS_TOKEN", "synthetic-credential")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    requests = []

    def respond(request):
        requests.append((request.method, request.url.path))
        if request.url.path == "/api/v1/sessions/saved-chat/settings":
            return _ok_json({"id": "saved-chat", "revision": 2})
        return _ok_json({"detail": "Session not found"}, 404)

    monkeypatch.setattr(commands, "GatewayClient", lambda endpoint, token, **kwargs: GatewayClient(
        endpoint, token, transport=_transport(respond), **kwargs,
    ))
    assert main(["sessions", "link", "saved-chat", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"url": "https://fixture.invalid/#conversation=saved-chat"}
    assert main(["sessions", "link", "unknown", "--json"]) == 1
    assert capsys.readouterr().out == ""
    assert requests == [("GET", "/api/v1/sessions/saved-chat/settings"),
                        ("GET", "/api/v1/sessions/unknown/settings")]


@pytest.mark.parametrize(("revision", "name"), [
    (None, "Updated name"), (3, "Updated name"), (5, "Updated name"), (4, "Other name"),
])
def test_cli_session_edit_rejects_an_unconfirmed_receipt_without_retry(
    revision, name, monkeypatch, capsys, tmp_path,
):
    from mnerys_cli.cli import main

    monkeypatch.setenv("MNERYS_ENDPOINT", "https://fixture.invalid")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    seen = []

    def respond(request):
        seen.append((request.method, request.url.path, request.content))
        if request.method == "GET":
            return _ok_json({"id": "saved-chat", "revision": 3})
        return _ok_json({"id": "saved-chat", "name": name, "revision": revision})

    monkeypatch.setattr(commands, "GatewayClient", lambda endpoint, token, **kwargs: GatewayClient(
        endpoint, token, transport=_transport(respond), **kwargs,
    ))
    arguments = ["sessions", "edit", "saved-chat", "--name", "Updated name", "--json"]
    assert main(arguments) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "did not confirm the conversation edit" in captured.err
    assert [(method, path) for method, path, _ in seen] == [
        ("GET", "/api/v1/sessions/saved-chat/settings"), ("PATCH", "/api/v1/sessions/saved-chat"),
    ]
    assert json.loads(seen[1][2]) == {"name": "Updated name", "expected_revision": 3}


@pytest.mark.parametrize("option", ["--name", "--model", "--endpoint-id"])
def test_cli_session_edit_rejects_blank_values_before_connecting(option, monkeypatch, capsys):
    from mnerys_cli.cli import main

    monkeypatch.setattr(commands, "GatewayClient", lambda *_, **__: pytest.fail("Opened a Gateway client"))
    assert main(["sessions", "edit", "saved-chat", option, " "]) == 2
    assert option + " requires a nonblank value" in capsys.readouterr().err


@pytest.mark.parametrize("cwd", ["", " ", "\n", "before\nafter", "x" * 4097])
def test_cli_session_edit_requires_explicit_clear_for_blank_cwd(cwd, monkeypatch, capsys):
    from mnerys_cli.cli import main

    monkeypatch.setattr(commands, "GatewayClient", lambda *_, **__: pytest.fail("Opened a Gateway client"))
    assert main(["sessions", "edit", "saved-chat", "--cwd", cwd]) == 2
    assert "Use --clear-cwd" in capsys.readouterr().err


@pytest.mark.parametrize("receipt", [{}, {"cwd": None}, {"cwd": ""}, {"cwd": {"path": "/other"}}])
@pytest.mark.parametrize("write", ["create", "edit"])
def test_cwd_write_requires_a_saved_directory_receipt(receipt, write):
    requests = []

    def respond(request):
        requests.append(request)
        body = {"id": "saved-chat", "revision": 4} | receipt
        if write == "create":
            return _ok_json(body | {"session_id": "saved-chat"}, 201)
        return _ok_json(body)

    with GatewayClient("https://fixture.invalid", None, transport=_transport(respond)) as client:
        with pytest.raises(MnerysCliError, match="before retrying"):
            if write == "create":
                client.create_session(cwd="~/project")
            else:
                client.edit_session("saved-chat", cwd="~/project", expected_revision=3)
    assert len(requests) == 1
    assert json.loads(requests[0].content)["cwd"] == "~/project"


@pytest.mark.parametrize(("receipt", "expected"), [
    ({}, "cwd (Gateway): not reported"),
    ({"cwd": None}, "cwd (Gateway): no saved directory selected"),
    ({"cwd": "/gateway/confirmed"}, "cwd (Gateway): /gateway/confirmed"),
])
def test_cli_distinguishes_cwd_settings_without_changing_json(receipt, expected, monkeypatch, capsys, tmp_path):
    from mnerys_cli.cli import main

    monkeypatch.setenv("MNERYS_ENDPOINT", "https://fixture.invalid")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    requests = []
    row = {"id": "saved-chat", "revision": 3} | receipt

    def respond(request):
        requests.append((request.method, request.url.path))
        return _ok_json(row)

    monkeypatch.setattr(commands, "GatewayClient", lambda endpoint, token, **kwargs: GatewayClient(
        endpoint, token, transport=_transport(respond), **kwargs,
    ))
    args = ["sessions", "settings", "saved-chat"]
    assert main(args) == 0
    assert expected in capsys.readouterr().out.splitlines()
    assert main(args + ["--json"]) == 0
    assert json.loads(capsys.readouterr().out) == row
    assert requests == [("GET", "/api/v1/sessions/saved-chat/settings")] * 2


@pytest.mark.parametrize("cwd", ["", " ", ["/other"], "/tmp/first\nsecond"])
def test_cli_rejects_invalid_saved_cwd_shape(cwd):
    with GatewayClient("https://fixture.invalid", None, transport=_transport(
        lambda _request: _ok_json({"id": "saved-chat", "cwd": cwd}),
    )) as client, pytest.raises(MnerysCliError, match="invalid conversation settings"):
        client.session_settings("saved-chat")


@pytest.mark.parametrize(("expected", "receipt"), [(3, 4), (None, None)])
def test_cli_session_edit_preserves_confirmed_and_legacy_receipts(expected, receipt):
    def respond(request):
        assert request.method == "PATCH" and request.url.path == "/api/v1/sessions/saved-chat"
        return _ok_json({"id": "saved-chat", "name": "Updated name", "revision": receipt})

    patch = {"name": "Updated name"}
    if expected is not None:
        patch["expected_revision"] = expected
    with GatewayClient("http://gateway.test", "synthetic", transport=_transport(respond)) as client:
        assert client.edit_session("saved-chat", **patch) == {
            "id": "saved-chat", "name": "Updated name", "revision": receipt,
        }


def test_explicit_conversation_creation_uses_one_gateway_request(monkeypatch, capsys, tmp_path):
    from mnerys_cli.cli import main

    monkeypatch.setenv("MNERYS_ENDPOINT", "https://fixture.invalid")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    requests = []
    public = {
        "id": "new-chat", "session_id": "new-chat", "name": "New plan",
        "model": "vendor/model", "mode": "chat", "cwd": "/srv/canonical-project",
    }

    def respond(request):
        requests.append(request)
        return _ok_json(public | {"ignored": "unrecognized server field"}, 201)

    monkeypatch.setattr(commands, "GatewayClient", lambda endpoint, token, **kwargs: GatewayClient(
        endpoint, token, transport=_transport(respond), **kwargs,
    ))
    arguments = ["sessions", "new", "--name", "New plan", "--endpoint-id", "fixture",
                 "--model", "vendor/model", "--cwd", "/workspace/project"]
    assert main(arguments + ["--json"]) == 0
    assert json.loads(capsys.readouterr().out) == public
    request, = requests
    assert request.method == "POST" and request.url.path == "/api/v1/sessions"
    assert json.loads(request.content) == {
        "name": "New plan", "endpoint_id": "fixture", "model": "vendor/model", "cwd": "/workspace/project",
    }
    for invalid in (["chat-id"], ["--clear-cwd"], ["--reasoning", "high"],
                    ["--model", " "], ["--expected-revision", "1"], ["--limit", "3"]):
        assert main(["sessions", "new", *invalid]) == 2
    assert len(requests) == 1


@pytest.mark.parametrize("kind", ["lost", "redirect", "invalid", "mismatched"])
def test_conversation_creation_does_not_retry_unconfirmed_write(kind):
    requests = []

    def respond(request):
        requests.append(request)
        if kind == "lost":
            raise httpx.ReadTimeout("simulated lost response")
        if kind == "redirect":
            return httpx.Response(307, headers={"Location": "https://other.invalid/api/v1/sessions"})
        if kind == "invalid":
            return _ok_json({"id": "unsafe\ncommand", "session_id": "unsafe\ncommand"}, 201)
        return _ok_json({"id": "session-1", "session_id": "different"}, 201)

    with GatewayClient("https://fixture.invalid", None, transport=_transport(respond)) as client:
        with pytest.raises(MnerysCliError, match="sessions list.*before retrying"):
            client.create_session()
    assert len(requests) == 1


def test_cli_approvals_display_without_exposing_or_sending_actions(monkeypatch, capsys, tmp_path):
    from mnerys_cli.cli import main

    monkeypatch.setenv("MNERYS_ENDPOINT", "https://fixture.invalid")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.path == "/api/v1/sessions/chat-1/approvals":
            return _ok_json({"approvals": [{"approval_id": "review-1", "status": "pending", "tool_name": "note"}]})
        return _ok_json({"approval_id": "review-1", "session_id": "chat-1", "action": {
            "tool": "note", "effects": ["write"], "content": "private body", "workspace": "internal path",
        }})

    monkeypatch.setattr(commands, "GatewayClient", lambda endpoint, token, **kwargs: GatewayClient(
        endpoint, token, transport=_transport(respond), **kwargs,
    ))
    assert main(["approvals", "--session", "chat-1", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["approvals"][0]["status"] == "pending"
    assert main(["approvals", "show", "review-1", "--session", "chat-1", "--json"]) == 0
    visible = capsys.readouterr().out
    assert "private body" not in visible and "internal path" not in visible
    assert json.loads(visible)["decision_channel"] == "interactive_owner"
    assert dict(requests[-1].url.params) == {"session_id": "chat-1", "summary": "true"}
    assert all(request.method == "GET" for request in requests)


def test_chat_uploads_only_explicit_text_and_forwards_the_confirmed_reference(
    monkeypatch, tmp_path, capsys,
):
    import signal
    from mnerys_cli.cli import main

    monkeypatch.setenv("MNERYS_ENDPOINT", "https://fixture.invalid")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(signal, "signal", lambda *_args: None)
    file = tmp_path / "local-private-name.md"
    content = "Fixture text from the local file."
    file.write_text(content, encoding="utf-8")
    calls = []
    streamed = []

    def respond(request):
        calls.append(request)
        if request.url.path == "/api/v1/sessions/chat-1/settings":
            return _ok_json({"id": "chat-1", "revision": 0})
        if request.url.path == "/api/v1/attachments/text":
            assert request.content.decode() == content
            assert request.headers["Content-Type"] == "text/markdown"
            assert dict(request.url.params) == {"format": "md"}
            return _ok_json({"attachment_id": "upload-123.md"}, 201)
        assert request.url.path == "/api/v1/turns"
        assert json.loads(request.content) == {
            "session_id": "chat-1", "message": "Summary please", "mode": "chat",
            "attachment_ids": ["upload-123.md"],
        }
        return _ok_json({"turn_id": "test-turn"}, 201)

    monkeypatch.setattr(commands, "GatewayClient", lambda endpoint, token, **kw: GatewayClient(
        endpoint, token, transport=_transport(respond), **kw,
    ))
    monkeypatch.setattr(commands, "_stream_turn", lambda _client, turn, session, _args: streamed.append((turn, session)))
    assert main(["chat", "--mode", "agent", "--session", "chat-1", "--attach", str(file), "check"]) == 2
    assert not calls
    assert main(["chat", "--session", "chat-1", "--attach", str(file), "Summary please"]) == 0
    assert streamed == [("test-turn", "chat-1")]
    assert [request.url.path for request in calls] == [
        "/api/v1/sessions/chat-1/settings", "/api/v1/attachments/text", "/api/v1/turns",
    ]
    assert str(file) not in str(calls) and content not in capsys.readouterr().out


def test_invalid_local_file_prevents_all_network_calls(tmp_path):
    file = tmp_path / "binary.txt"
    file.write_bytes(b"\x00\xff")
    with pytest.raises(MnerysCliError, match="UTF-8"):
        commands._read_text_attachments([str(file)], "chat")
    summary = tmp_path / "oversized.md"
    summary.write_bytes(b"a" * 32769)
    with pytest.raises(MnerysCliError, match="32 KiB"):
        commands._read_text_attachments([str(summary)], "chat")


def test_cli_replay_preserves_last_cursor_and_rejects_an_incomplete_page(monkeypatch, tmp_path, capsys):
    from mnerys_cli.cli import main

    monkeypatch.setenv("MNERYS_ENDPOINT", "https://fixture.invalid")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    calls = []
    replies = [
        _sse([{"sequence": 5, "kind": "message.delta", "payload": {"text": "fixture output"}}]),
        httpx.Response(200, text='event: error\ndata: {"status":404}\n\n'),
    ]

    def respond(request):
        calls.append(request)
        return replies.pop(0)

    monkeypatch.setattr(commands, "GatewayClient", lambda endpoint, token, **kw: GatewayClient(
        endpoint, token, transport=_transport(respond), **kw,
    ))
    args = ["turns", "replay", "existing-turn", "--after", "3", "--limit", "9", "--json"]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["last_sequence"] == 5
    assert main(args) == 1
    out = capsys.readouterr()
    assert not out.out and "could not confirm" in out.err
    assert all(request.method == "GET" for request in calls)
    assert dict(calls[0].url.params) == {"after_seq": "3", "limit": "9"}


def test_model_catalog_preserves_distinct_routes_without_echoing_unknown_fields():
    rows = [
        {"id": "vendor/shared", "endpoint_id": "route-a", "host": "example.test",
         "image_input_cached": True, "extra": {"private": "should not leave the gateway"}},
        {"id": "vendor/shared", "endpoint_id": "route-b", "image_input_cached": "true"},
        {"id": "legacy"},
    ]
    with GatewayClient("https://gateway.test", "fixture", transport=_transport(
        lambda _: _ok_json({"models": rows}),
    )) as client:
        assert client.models() == [
            {"id": "vendor/shared", "endpoint_id": "route-a", "host": "example.test", "image_input_cached": True},
            {"id": "vendor/shared", "endpoint_id": "route-b"},
            {"id": "legacy"},
        ]


@pytest.mark.parametrize("rows", [
    [{"id": "same", "endpoint_id": "route"}, {"id": "same", "endpoint_id": "route"}],
    [{"id": "legacy"}, {"id": "legacy"}],
    [{"id": "name\n"}],
    [{"id": "model", "endpoint_id": {}}],
    [{"id": "model", "endpoint_id": " "}],
    [{"id": "model", "host": {"private": "not a host"}}],
])
def test_model_catalog_refuses_ambiguous_or_malformed_route_metadata(rows):
    with GatewayClient("https://gateway.test", "fixture", transport=_transport(
        lambda _: _ok_json({"models": rows}),
    )) as client:
        with pytest.raises(MnerysCliError, match="valid model catalog"):
            client.models()


def test_models_filter_uses_registered_endpoint_id_not_model_alias(monkeypatch, capsys, tmp_path):
    from mnerys_cli.cli import main

    monkeypatch.setenv("MNERYS_ENDPOINT", "https://fixture.invalid")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(commands, "GatewayClient", lambda endpoint, token: GatewayClient(
        endpoint, token, transport=_transport(lambda _request: _ok_json({"models": [
            {"id": "vendor/shared", "endpoint_id": "provider-a"},
            {"id": "vendor/shared", "endpoint_id": "provider-b"},
        ]})),
    ))
    assert main(["models", "list", "--endpoint-id", "provider-b", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [{"id": "vendor/shared", "endpoint_id": "provider-b"}]


def test_models_image_filter_requires_exact_boolean_evidence(monkeypatch, capsys, tmp_path):
    from mnerys_cli.cli import main

    monkeypatch.setenv("MNERYS_ENDPOINT", "https://fixture.invalid")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    supported = {"id": "same-model", "endpoint_id": "vision", "image_input_cached": True}
    monkeypatch.setattr(commands, "GatewayClient", lambda endpoint, token: GatewayClient(
        endpoint, token, transport=_transport(lambda _request: _ok_json({"models": [
            supported,
            {"id": "same-model", "endpoint_id": "unknown"},
            {"id": "not-confirmed", "endpoint_id": "vision", "image_input_cached": "true"},
        ]})),
    ))
    assert main(["models", "list", "--image-capable", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [supported]
    assert main(["models", "list", "--image-capable", "--endpoint-id", "unknown", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []


def test_turn_link_uses_only_profile_url_and_refuses_userinfo(monkeypatch, capsys, tmp_path):
    from mnerys_cli.cli import main
    from mnerys_cli import config

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("MNERYS_ENDPOINT", raising=False)
    monkeypatch.setattr(commands, "load_profiles", lambda: {
        "active": "saved", "profiles": {"saved": {"endpoint": "https://fixture.invalid/mnerys/"}},
    })

    def no_secret(*_args):
        pytest.fail("a view link must not access the profile credential")

    monkeypatch.setattr(config, "_read_credential", no_secret)
    assert main(["turns", "link", "fixture-turn", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"url": "https://fixture.invalid/mnerys/turns/fixture-turn"}
    monkeypatch.setenv("MNERYS_ENDPOINT", "https://name:fixture-secret@fixture.invalid")
    assert main(["turns", "link", "fixture-turn"]) == 2
    out = capsys.readouterr()
    assert not out.out and "fixture-secret" not in out.err


def test_watch_reads_exact_status_and_explicitly_reports_timeout(monkeypatch, capsys, tmp_path):
    from mnerys_cli.cli import main

    monkeypatch.setenv("MNERYS_ENDPOINT", "https://fixture.invalid")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    clock = [0.0]
    monkeypatch.setattr(commands.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(commands.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    calls = []
    states = ["running", "completed"]

    def respond(request):
        calls.append((request.method, request.url.path))
        assert request.extensions["timeout"]["read"] <= 5.0
        status = states.pop(0)
        return _ok_json({"turn_id": "named-turn", "status": status, "text": "Saved." if status == "completed" else None})

    monkeypatch.setattr(commands, "GatewayClient", lambda endpoint, token: GatewayClient(
        endpoint, token, transport=_transport(respond),
    ))
    assert main(["turns", "watch", "named-turn", "--wait", "9", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "turn_id": "named-turn", "status": "completed", "text": "Saved.", "timed_out": False,
    }
    states.append("running")
    assert main(["turns", "watch", "named-turn", "--wait", "1", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["timed_out"] is True
    assert calls == [("GET", "/api/v1/turns/named-turn/saved-view")] * 3


def test_live_watch_stops_on_unavailable_receipt_and_rechecks_only_when_requested(monkeypatch, capsys, tmp_path):
    from mnerys_cli.cli import main

    monkeypatch.setenv("MNERYS_ENDPOINT", "https://fixture.invalid")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(commands.time, "sleep", lambda _seconds: None)
    calls = []
    responses = iter([
        _ok_json({"turn_id": "named-turn", "status": "running", "text": None,
                  "next_after_text": 1, "preview": "Partial response."}),
        _ok_json({"detail": "Internal diagnostic text."}, status=503),
        _ok_json({"turn_id": "named-turn", "status": "interrupted", "text": None,
                  "next_after_text": 1, "preview": ""}),
    ])

    def respond(request):
        calls.append((request.method, request.url.path, request.url.params["after_text"]))
        return next(responses)

    monkeypatch.setattr(commands, "GatewayClient", lambda endpoint, token: GatewayClient(
        endpoint, token, transport=_transport(respond),
    ))
    args = ["turns", "watch", "named-turn", "--wait", "9", "--live"]
    saved_view = "/api/v1/turns/named-turn/saved-view"
    assert main(args) == 1
    failed = capsys.readouterr()
    assert not failed.out
    assert "Partial response.\n" in failed.err
    assert "Could not confirm the saved turn status." in failed.err
    assert "watch the same turn again" in failed.err
    assert "Internal diagnostic text." not in failed.err
    assert calls == [("GET", saved_view, "0"), ("GET", saved_view, "1")]

    assert main(args) == 0
    settled = capsys.readouterr()
    assert "Status: interrupted" in settled.out
    assert "Effects could not be confirmed. Verify what happened before trying again." in settled.out
    assert "Partial response." not in settled.out
    assert calls[-1] == ("GET", saved_view, "0")


def test_watch_authentication_refusal_stays_distinct_and_does_not_retry(monkeypatch, capsys, tmp_path):
    from mnerys_cli.cli import main

    monkeypatch.setenv("MNERYS_ENDPOINT", "https://fixture.invalid")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    calls = []

    def respond(request):
        calls.append(request.method)
        return _ok_json({"detail": "Internal authentication details."}, status=403)

    monkeypatch.setattr(commands, "GatewayClient", lambda endpoint, token: GatewayClient(
        endpoint, token, transport=_transport(respond),
    ))
    assert main(["turns", "watch", "named-turn", "--wait", "9", "--json"]) == 4
    denied = capsys.readouterr()
    assert not denied.out and "Gateway refused access to this saved turn." in denied.err
    assert "Internal authentication details." not in denied.err
    assert calls == ["GET"]


def test_reviewed_reminder_cancel_does_not_retry_without_revision_on_legacy_gateway():
    calls = []
    identifier = "gwr-" + "c" * 32

    def handler(request):
        calls.append(request.method)
        assert request.url.path == f"/api/v1/workflows/reminders/{identifier}/cancel"
        assert json.loads(request.content) == {"expected_revision": 3}
        return _ok_json({"detail": "Method Not Allowed"}, status=405)

    with GatewayClient("https://gateway.test", "fixture", transport=_transport(handler)) as client:
        with pytest.raises(MnerysCliError, match="405"):
            client.cancel_reminder(identifier, expected_revision=3)
    assert calls == ["PATCH"]


def test_model_limits_output_accepts_exact_session_and_only_public_fields():
    sample = {
        "session_id": "s-exact", "model": "vendor/sample", "endpoint_id": "route-a", "revision": 7,
        "context_length": 8192, "context_source": "provider",
        "max_output_tokens": True, "max_output_source": "provider",
        "max_tokens_override": None, "effective_output_tokens": None,
        "endpoint_url": "https://private.invalid/v1",
        "other_metadata": "must-not-print",
    }

    def handler(request):
        assert request.url.path == "/api/v1/sessions/s-exact/limits"
        return _ok_json(sample)

    with GatewayClient("https://gateway.test", "fixture", transport=_transport(handler)) as client:
        got = client.model_limits("s-exact")
        assert got == {
            "session_id": "s-exact", "model": "vendor/sample", "endpoint_id": "route-a", "revision": 7,
            "context_length": 8192, "context_source": "provider",
            "max_output_tokens": None, "max_output_source": "unknown",
            "max_tokens_override": None, "effective_output_tokens": None,
        }
        sample["session_id"] = "s-stale"
        with pytest.raises(MnerysCliError, match="exact conversation"):
            client.model_limits("s-exact")


def test_model_limits_supports_older_exact_session_response_without_route_metadata():
    def handler(_request):
        return _ok_json({"session_id": "old-session", "model": "fixture", "context_length": None})

    with GatewayClient("https://gateway.test", "fixture", transport=_transport(handler)) as client:
        result = client.model_limits("old-session")
        assert result["model"] == "fixture" and result["context_source"] == "unknown"
        assert "endpoint_id" not in result and "revision" not in result


@pytest.mark.parametrize("revision, reviewed", [(4, ["identity"]), (8, [])])
def test_cli_checklist_does_not_confirm_a_wrong_restart_receipt(revision, reviewed):
    with GatewayClient("https://gateway.test", "fixture", transport=_transport(lambda _request: _ok_json({
        "status": "in_progress", "revision": revision, "steps": ["identity"], "reviewed": reviewed,
    }))) as client:
        with pytest.raises(MnerysCliError, match="checklist change"):
            client.update_onboarding("restart", 3, before={
                "status": "skipped", "revision": 3, "steps": ["identity"], "reviewed": ["identity"],
            })


@pytest.mark.parametrize(("action", "status", "reviewed", "revision"), [
    ("resume", "skipped", ["identity"], 4),
    ("resume", "in_progress", [], 4),
    ("skip", "in_progress", ["identity"], 4),
    ("finish", "completed", ["identity"], 4),
    ("finish", "in_progress", ["identity", "memory"], 4),
    ("skip", "skipped", ["identity", "memory"], 3),
])
def test_cli_onboarding_does_not_report_an_unconfirmed_transition(
    action, status, reviewed, revision, monkeypatch, capsys, tmp_path,
):
    from mnerys_cli.cli import main

    monkeypatch.setenv("MNERYS_ENDPOINT", "https://fixture.invalid")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    original_reviewed = ["identity"] if action == "resume" else ["identity", "memory"]
    initial_status = "skipped" if action == "resume" else "in_progress"
    expected = {"steps": ["identity", "memory"], "reviewed": original_reviewed,
                "status": initial_status, "revision": 3}
    requests = []

    def respond(request):
        requests.append(request.method)
        assert request.url.path == "/api/v1/onboarding"
        if request.method == "GET":
            return _ok_json(expected)
        assert request.method == "PATCH"
        assert json.loads(request.content) == {"action": action, "revision": 3}
        return _ok_json(expected | {"status": status, "reviewed": reviewed, "revision": revision})

    monkeypatch.setattr(commands, "GatewayClient", lambda endpoint, token, **kwargs: GatewayClient(
        endpoint, token, transport=_transport(respond), **kwargs,
    ))
    assert main(["onboarding", action, "--json"]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "did not confirm the requested checklist change" in output.err
    assert requests == ["GET", "PATCH"]


@pytest.mark.parametrize(("action", "before_status", "before_reviewed", "step", "after_status", "after_reviewed"), [
    ("resume", "skipped", ["identity"], None, "in_progress", ["identity"]),
    ("resume", "completed", ["identity", "memory"], None, "completed", ["identity", "memory"]),
    ("skip", "skipped", ["identity"], None, "skipped", ["identity"]),
    ("skip", "completed", ["identity", "memory"], None, "completed", ["identity", "memory"]),
    ("finish", "in_progress", ["identity", "memory"], None, "completed", ["identity", "memory"]),
    ("restart", "in_progress", [], None, "in_progress", []),
    ("review", "in_progress", ["identity"], "identity", "in_progress", ["identity"]),
    ("review", "in_progress", ["identity"], "memory", "in_progress", ["identity", "memory"]),
])
def test_cli_onboarding_accepts_exact_transitions_and_confirmed_noops(
    action, before_status, before_reviewed, step, after_status, after_reviewed,
):
    before = {"status": before_status, "reviewed": before_reviewed, "steps": ["identity", "memory"], "revision": 3}
    delta = int(before_status != after_status or before_reviewed != after_reviewed)
    after = before | {"status": after_status, "reviewed": after_reviewed, "revision": before["revision"] + delta}
    requests = []

    def respond(request):
        requests.append(request.method)
        return _ok_json(after)

    with GatewayClient("https://gateway.test", "fixture", transport=_transport(respond)) as client:
        assert client.update_onboarding(action, 3, before=before, step=step) == after
    assert requests == ["PATCH"]


def test_models_command_does_not_report_an_invalid_catalog_as_empty(monkeypatch, capsys, tmp_path):
    from mnerys_cli.cli import main

    monkeypatch.setenv("MNERYS_ENDPOINT", "https://fixture.invalid")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(commands, "GatewayClient", lambda endpoint, token: GatewayClient(
        endpoint, token, transport=_transport(lambda _request: _ok_json({})),
    ))
    assert main(["models", "list", "--json"]) != 0
    output = capsys.readouterr()
    assert output.out == ""
    assert "valid model catalog" in output.err


def test_cli_turn_status_reports_invalid_gateway_response_without_a_traceback(
    monkeypatch, tmp_path, capsys,
):
    from mnerys_cli.cli import main

    monkeypatch.setenv("MNERYS_ENDPOINT", "https://fixture.invalid")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    calls = []
    expected = {"turn_id": "exact-turn", "session_id": "saved-chat", "status": "completed", "terminal": None}
    replies = [
        httpx.Response(200, text="<html>fixture reverse proxy response</html>"),
        _ok_json({**expected, "turn_id": "different-turn"}),
        _ok_json({**expected, "session_id": None}),
        _ok_json({**expected, "session_id": {"message": "fixture unrelated data"}}),
        _ok_json({**expected, "status": "unexpected"}),
        _ok_json({**expected, "terminal": {"message": "fixture unrelated data"}}),
        _ok_json({**expected, "terminal": "not-a-timestamp"}),
        _ok_json({**expected, "irrelevant": "fixture unrelated data"}),
    ]

    def respond(request):
        calls.append((request.method, request.url.path))
        return replies.pop(0)

    monkeypatch.setattr(commands, "GatewayClient", lambda endpoint, token, **kw: GatewayClient(
        endpoint, token, transport=_transport(respond), **kw,
    ))
    args = ["turns", "status", "exact-turn", "--json"]
    count = len(replies)
    for _ in range(count - 1):
        assert main(args) == 1
        out = capsys.readouterr()
        assert not out.out and "Gateway did not confirm the turn status" in out.err
        assert "Traceback" not in out.err and "fixture reverse proxy response" not in out.err
        assert "fixture unrelated data" not in out.err
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out) == expected
    assert calls == [("GET", "/api/v1/turns/exact-turn")] * count


@pytest.mark.parametrize("state, terminal", [
    ("done", None), ("error", None), ("stopped", None),
    ("running", None), ("completed", "2026-12-04T12:00:00.123456"),
    ("approval_decided", "2026-12-04T15:00:00Z"),
])
def test_turn_status_keeps_native_durable_and_legacy_volatile_states(state, terminal):
    snapshot = {"turn_id": "turn-1", "session_id": "session-1", "status": state, "terminal": terminal}
    with GatewayClient("https://gateway.test", "fixture", transport=_transport(
        lambda _request: _ok_json(snapshot),
    )) as client:
        assert client.turn_snapshot("turn-1") == snapshot


@pytest.mark.parametrize("events,expected,error", [
    ([("message.delta", {"text": "partial"}),
      ("message.final", {"text": "Final answer."}), ("turn.completed", {})],
     "Final answer.", None),
    ([("message.final", {"text": ""}), ("turn.completed", {})], "", None),
    ([("message.delta", {"text": "partial"}), ("turn.completed", {})],
     None, "Gateway did not confirm the final reply"),
    ([("message.delta", {"text": "partial"}), ("turn.failed", {"code": "fixture"})],
     None, "turn failed on the Gateway"),
    ([("message.delta", {"text": "partial"}), ("turn.cancelled", {"effects": "unknown"})],
     None, "turn cancelled on the Gateway"),
])
def test_structured_chat_uses_confirmed_events_without_a_status_request(events, expected, error, capsys):
    from mnerys_cli.errors import Cancelled

    called = []

    def handler(request):
        called.append((request.method, request.url.path, dict(request.url.params)))
        return _sse([
            {"sequence": sequence, "kind": kind, "payload": payload}
            for sequence, (kind, payload) in enumerate(events, start=1)
        ])

    with GatewayClient("https://fixture.invalid", "test-token", transport=_transport(handler)) as client:
        if error:
            with pytest.raises((MnerysCliError, Cancelled), match=error):
                commands._stream_turn(client, "t1", "s1", _args(json=True))
            assert capsys.readouterr().out == ""
        else:
            commands._stream_turn(client, "t1", "s1", _args(json=True))
            assert json.loads(capsys.readouterr().out) == {
                "turn_id": "t1", "status": "completed", "text": expected,
            }
    assert called == [("GET", "/api/v1/turns/t1/events", {"after_seq": "0", "limit": "100"})]


@pytest.mark.parametrize("status", ["expired", "consumed", "denied", "superseded"])
def test_cli_approval_show_recovers_exact_terminal_history(status, monkeypatch, capsys, tmp_path):
    from mnerys_cli.cli import main

    monkeypatch.setenv("MNERYS_ENDPOINT", "https://fixture.invalid")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    calls = []

    def respond(request):
        calls.append((request.method, request.url.path))
        if request.url.path == "/api/v1/approvals/review-1":
            assert dict(request.url.params) == {"session_id": "chat-1", "summary": "true"}
            return _ok_json({"detail": "Approval not found"}, 404)
        assert request.url.path == "/api/v1/sessions/chat-1/approvals"
        return _ok_json({"approvals": [
            {"approval_id": "review-other", "status": "pending"},
            {"approval_id": "review-1", "status": status, "turn_id": "turn-1", "tool_name": "note", "action": "private body"},
        ]})

    monkeypatch.setattr(commands, "GatewayClient", lambda endpoint, token, **kwargs: GatewayClient(
        endpoint, token, transport=_transport(respond), **kwargs,
    ))
    assert main(["approvals", "show", "review-1", "--session", "chat-1", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "approval_id": "review-1", "session_id": "chat-1", "status": status, "tool_name": "note",
        "effects": [], "decision_channel": None,
    }
    assert calls == [("GET", "/api/v1/approvals/review-1"), ("GET", "/api/v1/sessions/chat-1/approvals")]


@pytest.mark.parametrize("rows", [
    [],
    [{"approval_id": "review-other", "status": "expired"}],
    [{"approval_id": "review-1", "status": "pending"}],
    [{"approval_id": "review-1", "status": "expired"}, {"approval_id": "review-1", "status": "denied"}],
])
def test_cli_approval_show_does_not_report_an_unconfirmed_historical_match(rows):
    def respond(request):
        assert request.method == "GET"
        if request.url.path == "/api/v1/approvals/review-1":
            return _ok_json({"detail": "Approval not found"}, 404)
        return _ok_json({"approvals": rows})

    with GatewayClient("https://fixture.invalid", "tok", transport=_transport(respond)) as client:
        with pytest.raises(MnerysCliError, match="No current preview or matching terminal approval"):
            client.approval_preview("chat-1", "review-1")


@pytest.mark.parametrize("status", [200, 401, 403, 503])
def test_cli_approval_show_recovers_only_a_missing_preview(status):
    calls = []

    def respond(request):
        calls.append(request.url.path)
        return _ok_json({"approval_id": "review-1", "session_id": "wrong-session", "action": {}}, status)

    with GatewayClient("https://fixture.invalid", "tok", transport=_transport(respond)) as client:
        with pytest.raises(MnerysCliError):
            client.approval_preview("chat-1", "review-1")
    assert calls == ["/api/v1/approvals/review-1"]
