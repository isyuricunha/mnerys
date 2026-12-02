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
        assert client.get("/api/v1/agents", headers=alice).json() == {
            "agents": [{"id": "chat", "modes": ["chat", "agent"]}],
        }

    reopened = AgentProfileStore(tmp_path)
    assert reopened.get("alice", "fixture")["documents"]["SOUL.md"] == "Owner-only context"
    assert reopened.get("bob", "fixture") is None


def test_same_profile_slug_is_independent_across_accounts(tmp_path):
    store = AgentProfileStore(tmp_path)
    store.put("alice", "default", "Alice", {"USER.md": "Alice fixture"}, make_default=True)
    store.put("bob", "default", "Bob", {"USER.md": "Bob fixture"})
    assert store.get("alice", "default")["name"] == "Alice"
    assert store.get("bob", "default")["name"] == "Bob"
    assert store.list("alice")["default_profile_id"] == "default"
    assert store.list("bob")["default_profile_id"] is None
