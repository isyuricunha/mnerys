import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes import gateway_api
from src.agent_profiles import AgentProfileStore
from src.gateway_admission import Principal


def test_gateway_profile_configuration_is_private_durable_and_not_execution_authority(tmp_path, monkeypatch):
    monkeypatch.setattr("src.constants.DATA_DIR", str(tmp_path))

    def principal(request):
        user = request.headers.get("x-fixture-owner")
        kind = "bearer" if request.headers.get("x-fixture-delegated") else "browser"
        return Principal(owner_id=user, credential_kind=kind)

    monkeypatch.setattr(gateway_api, "principal_for_chat_request", principal)
    app = FastAPI()
    app.include_router(gateway_api.router)
    base = "/api/v1/agent-profiles"
    default = "/api/v1/agent-profile-default"
    alice = {"x-fixture-owner": "alice"}
    bob = {"x-fixture-owner": "bob"}
    delegated = {**alice, "x-fixture-delegated": "yes"}

    with TestClient(app) as client:
        assert client.get(base).status_code == 401
        body = {"name": "Fixture", "make_default": True,
                "documents": {"SOUL.md": "Owner-only context", "AGENTS.md": "Fixture guidance."}}
        assert client.put(f"{base}/fixture", headers=alice, json={**body, "tools": ["fixture"]}).status_code == 422
        assert client.put(f"{base}/fixture", headers=alice, json={**body, "documents": {"../other": "x"}}).status_code == 400
        assert client.put(f"{base}/fixture", headers=delegated, json=body).status_code == 403
        saved = client.put(f"{base}/fixture", headers=alice, json=body)
        assert saved.status_code == 200
        assert saved.headers["cache-control"] == "no-store"
        edited = body | {"name": "Revised fixture"}
        assert client.put(f"{base}/fixture", headers=alice, json=edited).status_code == 409
        edited["expected_revision"] = saved.json()["revision"]
        newer = client.put(f"{base}/fixture", headers=alice, json=edited)
        assert newer.status_code == 200 and newer.json()["revision"] != saved.json()["revision"]
        assert client.put(f"{base}/fixture", headers=alice, json=edited).status_code == 409
        assert client.get(f"{base}/fixture", headers=bob).status_code == 404
        assert client.get(f"{base}/fixture", headers=delegated).status_code == 403
        assert client.get(base, headers=bob).json() == {"default_profile_id": None, "profiles": []}
        assert client.get(base, headers=alice).json() == {
            "default_profile_id": "fixture", "profiles": [{"id": "fixture", "name": "Revised fixture"}],
        }
        assert client.get(f"{base}/fixture", headers=alice).headers["cache-control"] == "no-store"
        assert client.get(base, headers=alice).headers["cache-control"] == "no-store"
        assert client.get("/api/v1/agents", headers=alice).json() == {
            "agents": [{"id": "chat", "modes": ["chat", "agent"]}],
        }
        request = {"profile_id": None, "expected_profile_id": "fixture"}
        assert client.put(default, headers=alice, json={"profile_id": None}).status_code == 422
        assert client.put(default, headers=delegated, json=request).status_code == 403
        assert client.put(default, headers=bob, json={
            "profile_id": "fixture", "expected_profile_id": None,
        }).status_code == 404
        alternate = client.put(f"{base}/alternate", headers=alice, json={"name": "Alternate"})
        assert alternate.status_code == 200
        assert client.put(default, headers=alice, json={**request, "profile_id": "alternate"}).json() == {
            "default_profile_id": "alternate",
        }
        assert client.put(default, headers=alice, json=request).status_code == 409
        cleared = client.put(default, headers=alice, json={**request, "expected_profile_id": "alternate"})
        assert cleared.json() == {"default_profile_id": None}
        assert cleared.headers["cache-control"] == "no-store"

    reopened = AgentProfileStore(tmp_path)
    assert reopened.get("alice", "fixture")["documents"]["SOUL.md"] == "Owner-only context"
    assert reopened.get("bob", "fixture") is None
    assert reopened.select("alice") is None
    assert reopened.select("alice", "fixture")["revision"] == newer.json()["revision"]


def test_same_profile_slug_is_independent_across_accounts(tmp_path):
    store = AgentProfileStore(tmp_path)
    store.put("alice", "default", "Alice", {"USER.md": "Alice fixture"}, make_default=True)
    store.put("bob", "default", "Bob", {"USER.md": "Bob fixture"})
    assert store.get("alice", "default")["name"] == "Alice"
    assert store.get("bob", "default")["name"] == "Bob"
    assert store.list("alice")["default_profile_id"] == "default"
    assert store.list("bob")["default_profile_id"] is None


@pytest.mark.asyncio
async def test_compaction_does_not_send_private_profile_documents_to_the_utility_model(
    tmp_path, monkeypatch,
):
    from types import SimpleNamespace

    from src import context_compactor as compactor
    from src.gateway_admission import GatewayAdmission, SessionOwnership
    from src.gateway_agent_profile_context import load_admitted_profile_context

    monkeypatch.setattr("src.constants.DATA_DIR", str(tmp_path))
    AgentProfileStore(tmp_path).put(
        "alice", "fixture", "Fixture", {"MEMORY.md": "PRIVATE PROFILE SENTINEL"}, make_default=True,
    )
    admission = GatewayAdmission().admit(
        Principal("alice", "browser"), "fixture", lambda _: SessionOwnership(owner_id="alice"),
    )
    session = SimpleNamespace(id="fixture", owner="alice")
    profile = load_admitted_profile_context(admission, session, session.id).model_messages(admission)
    seen = []

    async def utility(_url, _model, messages, **_options):
        seen.extend(messages)
        return "Safe summary."

    monkeypatch.setattr(compactor, "llm_call_async", utility)
    monkeypatch.setattr(compactor, "resolve_endpoint", lambda *args, **kwargs: (None, None, None))
    monkeypatch.setattr(compactor, "effort_for_call", lambda *args: None)
    monkeypatch.setattr(compactor, "estimate_tokens", lambda messages: 10000)
    history = [
        {"role": role, "content": text}
        for role, text in (("user", "Question"), ("assistant", "Answer"),
                           ("user", "Next question"), ("assistant", "Next answer"))
    ]
    plan = {}
    messages, _, changed = await compactor.maybe_compact(
        session, "http://localhost", "fixture", profile + history, owner="alice",
        persist=False, compaction_state=plan, context_length=4096,
    )
    assert changed and len(seen) == 2
    assert "Question" in repr(seen)
    assert "PRIVATE PROFILE SENTINEL" not in repr(seen) + repr(plan)
    assert plan["split_point"] == 2
    assert profile[0] in messages
    assert messages[-2:] == history[-2:]


def test_profile_delete_verifies_revision_and_preserves_other_profiles(tmp_path, monkeypatch):
    import os
    from pathlib import Path

    monkeypatch.setattr("src.constants.DATA_DIR", str(tmp_path))
    store = AgentProfileStore(tmp_path)

    def principal(request):
        kind = "bearer" if request.headers.get("x-fixture-delegated") else "browser"
        return Principal(request.headers.get("x-fixture-owner"), kind)

    monkeypatch.setattr(gateway_api, "principal_for_chat_request", principal)
    app = FastAPI()
    app.include_router(gateway_api.router)
    alice = {"x-fixture-owner": "alice"}
    bob = {"x-fixture-owner": "bob"}
    delegated = {**alice, "x-fixture-delegated": "yes"}
    store.put("alice", "untouched", "Keep", {"USER.md": "Kept."})
    first = store.put("alice", "remove", "Remove", {"MEMORY.md": "Delete me."}, make_default=True)
    if os.name == "posix":
        store.root.chmod(0o755)  # Upgrade an older permissive profile directory.
    update = store.put(
        "alice", "remove", "Remove", {"MEMORY.md": "Delete me."},
        expected_revision=first["revision"],
    )
    if os.name == "posix":
        assert store.root.stat().st_mode & 0o777 == 0o700
    assert first["revision"] != update["revision"]
    url = "/api/v1/agent-profiles/remove"
    params = {"expected_revision": update["revision"]}

    with TestClient(app) as client:
        assert client.delete(url, headers=alice).status_code == 422
        assert client.delete(url, headers=bob, params=params).status_code == 404
        assert client.delete(url, headers=delegated, params=params).status_code == 403
        assert client.delete(url, headers=alice, params={"expected_revision": first["revision"]}).status_code == 409
        deleted = client.delete(url, headers=alice, params=params)
        assert deleted.status_code == 204 and deleted.content == b""
        assert client.get(url, headers=alice).status_code == 404
        assert store.list("alice") == {
            "default_profile_id": None, "profiles": [{"id": "untouched", "name": "Keep"}],
        }
        profile_files = list(Path(store.root).glob("*.json"))
        assert len(profile_files) == 1 and "Delete me." not in profile_files[0].read_text()
        recreated = client.put(url, headers=alice, json={
            "name": "Remove", "documents": {"MEMORY.md": "Delete me."},
        })
        assert recreated.status_code == 200
        assert recreated.json()["revision"] != update["revision"]
        assert client.delete(url, headers=alice, params=params).status_code == 409
