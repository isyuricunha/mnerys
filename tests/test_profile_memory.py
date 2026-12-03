"""Explicit local profile memory: owner admission, consent and durable isolation."""
from concurrent.futures import ThreadPoolExecutor

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from routes import gateway_api
from src.agent_profiles import AgentProfileStore
from src.gateway_admission import Principal
from src.memory import MemoryManager
from src.profile_memory import ProfileMemoryStore


def test_profile_memory_owner_consent_export_and_forgetting(tmp_path, monkeypatch):
    monkeypatch.setattr("src.constants.DATA_DIR", str(tmp_path))

    def principal(request):
        return Principal(
            request.headers.get("x-owner"),
            "bearer" if request.headers.get("x-delegate") else "browser",
        )

    monkeypatch.setattr(gateway_api, "principal_for_chat_request", principal)
    app = FastAPI()
    app.include_router(gateway_api.router)
    store = AgentProfileStore(tmp_path)
    alice = {"x-owner": "alice"}
    bob = {"x-owner": "bob"}
    delegated = {**alice, "x-delegate": "yes"}
    profile = "/api/v1/agent-profiles/work"
    memories = profile + "/memories"
    consent = profile + "/memory-consent"
    work = store.put("alice", "work", "Work", {"MEMORY.md": "Persona source, not memory"})
    store.put("alice", "second", "Second", {})
    store.put("bob", "work", "Bob", {})
    account = MemoryManager(str(tmp_path))
    account.save([account.add_entry("Account memory", owner="alice")])
    entry = {"text": "Project's chosen terminology", "category": "project"}

    with TestClient(app) as client:
        assert client.get(memories, headers=delegated).status_code == 403
        assert client.get(memories).status_code == 401
        assert client.get(memories, headers=alice).json()["memories"] == []
        assert client.post(memories, headers=alice, json=entry | {
            "expected_revision": work["revision"],
        }).status_code == 409
        assert not (tmp_path / "agent-profile-memory").exists()
        enable = {"enabled": True, "expected_revision": work["revision"]}
        assert client.put(consent, headers=delegated, json=enable).status_code == 403
        assert client.put(consent, headers=bob, json=enable).status_code == 409
        enabled = client.put(consent, headers=alice, json=enable)
        assert enabled.status_code == 200 and enabled.json()["enabled"] is True
        rev = enabled.json()["revision"]
        assert rev != work["revision"]
        assert client.put(consent, headers=alice, json=enable).status_code == 409
        assert client.post(memories, headers=alice, json=entry | {
            "expected_revision": work["revision"],
        }).status_code == 409
        created = client.post(memories, headers=alice, json=entry | {"expected_revision": rev})
        assert created.status_code == 201 and created.headers["cache-control"] == "no-store"
        memory = created.json()
        assert memory["text"] == entry["text"]
        assert client.get(memories, headers=bob).json()["memories"] == []
        assert client.get("/api/v1/agent-profiles/second/memories", headers=alice).json()["memories"] == []
        assert client.delete(memories + "/" + memory["id"], headers=bob).status_code == 404
        assert client.delete(profile, headers=alice, params={"expected_revision": rev}).status_code == 409

        # Desktop/browser edits must not drop a previously chosen bank.
        updated = client.put(profile, headers=alice, json={
            "name": "Changed name", "documents": {}, "expected_revision": rev,
        })
        assert updated.status_code == 200 and updated.json()["memory_enabled"] is True
        assert "_memory_bank" not in updated.json()
        assert "_memory_bank" not in client.get(profile, headers=alice).json()
        disabled = client.put(consent, headers=alice, json={
            "enabled": False, "expected_revision": updated.json()["revision"],
        })
        assert disabled.json()["enabled"] is False
        snapshot = client.get(memories, headers=alice)
        assert snapshot.json() == {
            "format": "mnerys-profile-memory-v1", "profile_id": "work", "enabled": False, "memories": [memory],
        }
        assert snapshot.headers["cache-control"] == "no-store"
        assert memory not in account.load("alice")
        assert "Persona source" not in snapshot.text and "Account memory" not in snapshot.text
        reopened = ProfileMemoryStore(AgentProfileStore(tmp_path))
        assert reopened.export("alice", "work") == snapshot.json()
        assert client.delete(memories + "/" + memory["id"], headers=alice, params={
            "expected_revision": rev,
        }).status_code == 409
        assert client.get(memories, headers=alice).json() == snapshot.json()
        assert client.delete(memories + "/" + memory["id"], headers=alice, params={
            "expected_revision": disabled.json()["revision"],
        }).status_code == 204
        assert client.get(memories, headers=alice).json()["memories"] == []
        assert client.delete(profile, headers=alice, params={
            "expected_revision": disabled.json()["revision"],
        }).status_code == 204
        recreated = client.put(profile, headers=alice, json={"name": "New profile", "documents": {}})
        assert recreated.status_code == 200
        assert reopened.export("alice", "work")["memories"] == []
    assert [entry["text"] for entry in account.load("alice")] == ["Account memory"]


def test_profile_memory_serializes_writes_and_does_not_replace_corrupt_data(tmp_path):
    from src.memory import MemoryStoreUnreadable

    profiles = AgentProfileStore(tmp_path)
    profile = profiles.put("alice", "work", "Work", {})
    enabled = profiles.set_memory_enabled("alice", "work", enabled=True, expected_revision=profile["revision"])
    revision = enabled["revision"]

    def remember(index):
        return ProfileMemoryStore(AgentProfileStore(tmp_path)).remember(
            "alice", "work", text=f"fact {index}", category="fact", expected_revision=revision,
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        ids = {row["id"] for row in pool.map(remember, range(12))}
    scoped = ProfileMemoryStore(profiles)
    assert {m["id"] for m in scoped.export("alice", "work")["memories"]} == ids
    file = next((tmp_path / "agent-profile-memory").rglob("memory.json"))
    file.write_text('["incomplete"')
    with pytest.raises(MemoryStoreUnreadable):
        remember(13)
    with pytest.raises(MemoryStoreUnreadable):
        profiles.delete("alice", "work", expected_revision=revision)
    assert file.read_text() == '["incomplete"'


def test_stale_admitted_profile_never_recalls_after_opt_out(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from src.gateway_admission import GatewayAdmission, SessionOwnership
    from src.gateway_agent_profile_context import load_admitted_profile_context

    monkeypatch.setattr("src.constants.DATA_DIR", str(tmp_path))
    profiles = AgentProfileStore(tmp_path)
    first = profiles.put("alice", "a", "A", {"USER.md": "Documents remain separate."})
    enabled = profiles.set_memory_enabled("alice", "a", enabled=True, expected_revision=first["revision"])
    banks = ProfileMemoryStore(profiles)
    banks.remember("alice", "a", text="Project unicorn protocol", category="fact", expected_revision=enabled["revision"])
    banks.remember("alice", "a", text="Rare unconnected fragment", category="fact", expected_revision=enabled["revision"])
    proof = GatewayAdmission().admit(
        Principal("alice", "browser"), "session", lambda _: SessionOwnership(owner_id="alice"),
    )
    session = SimpleNamespace(id="session", owner="alice")
    context = load_admitted_profile_context(proof, session, "session", profile_id="a")
    before = context.model_messages(proof, query="unicorn protocol")
    assert "Project unicorn protocol" in repr(before)
    assert "Rare unconnected fragment" not in repr(before)
    assert "Project unicorn protocol" not in repr(context.model_messages(
        proof, query="unicorn protocol", include_memory=False,
    ))
    profiles.set_memory_enabled("alice", "a", enabled=False, expected_revision=enabled["revision"])
    after = context.model_messages(proof, query="unicorn protocol")
    assert "Project unicorn protocol" not in repr(after)
    assert "Documents remain separate." in repr(after)
    assert len(banks.export("alice", "a")["memories"]) == 2


def test_profile_memory_restore_is_idempotent_and_conflicts_do_not_write(tmp_path, monkeypatch):
    from uuid import uuid4

    monkeypatch.setattr("src.constants.DATA_DIR", str(tmp_path))
    monkeypatch.setattr(gateway_api, "principal_for_chat_request", lambda _request: Principal("alice", "browser"))
    app = FastAPI()
    app.include_router(gateway_api.router)
    profiles = AgentProfileStore(tmp_path)
    memories = ProfileMemoryStore(profiles)

    def configure(slug):
        profile = profiles.put("alice", slug, slug, {})
        return profiles.set_memory_enabled("alice", slug, enabled=True, expected_revision=profile["revision"])

    source, destination = configure("source"), configure("destination")
    saved = memories.remember("alice", "source", text="Keep this memory in a backup",
                              category="project", expected_revision=source["revision"])
    backup = memories.export("alice", "source")
    path = "/api/v1/agent-profiles/destination/memories/restore"
    item = {"backup": backup, "expected_revision": destination["revision"]}
    with TestClient(app) as client:
        first = client.post(path, json=item)
        assert first.status_code == 200 and first.headers["cache-control"] == "no-store"
        assert first.json() == {"added": 1, "unchanged": 0}
        assert client.post(path, json=item).json() == {"added": 0, "unchanged": 1}
        conflict = backup | {"memories": [
            saved | {"id": str(uuid4()), "text": "Must roll back this append"},
            saved | {"text": "Different text with an existing ID"},
        ]}
        assert client.post(path, json=item | {"backup": conflict}).status_code == 409
        assert client.post(path, json=item | {"backup": backup | {"format": "unknown"}}).status_code == 422
        assert client.post(path, json=item | {"backup": backup | {"owner": "foreign"}}).status_code == 422
        assert client.post(path, json=item | {"backup": backup | {
            "memories": [saved | {"text": " "}]
        }}).status_code == 422
        assert memories.export("alice", "destination")["memories"] == [saved]
        profiles.set_memory_enabled("alice", "destination", enabled=False, expected_revision=destination["revision"])
        assert client.post(path, json=item).status_code == 409
    # Restoring does not invalidate or mutate the original.
    assert memories.export("alice", "source") == backup
    assert ProfileMemoryStore(AgentProfileStore(tmp_path)).export("alice", "destination")["memories"] == [saved]


def test_owner_configured_retention_expires_recall_and_exports_without_reviving_data(tmp_path, monkeypatch):
    from uuid import uuid4

    wall = [2_000_000_000]
    monkeypatch.setattr("src.profile_memory.time.time", lambda: wall[0])
    monkeypatch.setattr("src.constants.DATA_DIR", str(tmp_path))
    monkeypatch.setattr(gateway_api, "principal_for_chat_request", lambda req: Principal(
        req.headers.get("x-owner"), "bearer" if req.headers.get("x-delegate") else "browser",
    ))
    app = FastAPI()
    app.include_router(gateway_api.router)
    profiles = AgentProfileStore(tmp_path)
    store = ProfileMemoryStore(profiles)
    row = profiles.put("alice", "science", "Science", {})
    enabled = profiles.set_memory_enabled("alice", "science", enabled=True, expected_revision=row["revision"])
    older = store.remember("alice", "science", text="Unicorn research thermodynamics", category="project",
                           expected_revision=enabled["revision"])
    wall[0] += 86500
    recent = store.remember("alice", "science", text="Unicorn research condensed matter", category="project",
                            expected_revision=enabled["revision"])
    headers = {"x-owner": "alice"}
    profile = "/api/v1/agent-profiles/science"
    policy = profile + "/memory-retention"
    request = {"max_age_days": 1, "expected_revision": enabled["revision"]}
    bank = next((tmp_path / "agent-profile-memory").rglob("memory.json"))

    with TestClient(app) as client:
        assert client.put(policy, json=request).status_code == 401
        assert client.put(policy, headers=headers | {"x-delegate": "true"}, json=request).status_code == 403
        assert client.put(policy, headers={"x-owner": "bob"}, json=request).status_code == 404
        for invalid in (True, 0, 3651, "1"):
            assert client.put(policy, headers=headers, json=request | {"max_age_days": invalid}).status_code == 422
        saved = client.put(policy, headers=headers, json=request)
        assert saved.status_code == 200 and saved.headers["cache-control"] == "no-store"
        current = saved.json()["revision"]
        assert current != enabled["revision"]
        assert client.put(policy, headers=headers, json=request).status_code == 409
        assert ProfileMemoryStore(AgentProfileStore(tmp_path)).recall(
            "alice", "science", "unicorn research", expected_revision=current,
        ) == (recent["text"],)
        assert older["id"] not in bank.read_text()
        exported = client.get(profile + "/memories", headers=headers).json()
        assert exported["memories"] == [recent]
        assert "max_age_days" not in exported  # Backup doesn't modify destination policy.
        restored = client.post(profile + "/memories/restore", headers=headers, json={
            "expected_revision": current,
            "backup": exported | {"memories": [
                older, {**recent, "id": str(uuid4()), "text": "No partial restoration"},
            ]},
        })
        assert restored.status_code == 409 and "retention" in restored.json()["detail"]
        assert "No partial restoration" not in bank.read_text()
        future = client.post(profile + "/memories/restore", headers=headers, json={
            "expected_revision": current,
            "backup": exported | {"memories": [recent | {"timestamp": wall[0] + 1}]},
        })
        assert future.status_code == 409 and "future timestamps" in future.json()["detail"]
        assert client.get(profile + "/memories", headers=headers).json() == exported

        # Changing a document doesn't silently loosen the policy. Clearing
        # it after the remaining fact expires cannot bring that fact back.
        modified = profiles.put("alice", "science", "Renamed", {"USER.md": "New document"}, expected_revision=current)
        assert modified["memory_max_age_days"] == 1
        wall[0] += 86400
        cleared = client.put(policy, headers=headers, json={"max_age_days": None, "expected_revision": modified["revision"]})
        assert cleared.status_code == 200 and cleared.json()["max_age_days"] is None
        assert client.get(profile + "/memories", headers=headers).json()["memories"] == []
        assert recent["id"] not in bank.read_text()
