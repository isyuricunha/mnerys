from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes import skills_routes
from services.memory import skill_history
from services.memory.skills import SkillsManager


def test_owner_can_preview_and_restore_a_skill_as_a_new_draft(tmp_path, monkeypatch):
    manager = SkillsManager(str(tmp_path))
    manager.add_skill(
        name="fixture-skill", owner="alice", source="learned", version="1.0.0",
        procedure=["Read original fixture"], status="published",
    )
    manager.record_use("fixture-skill", owner="alice")
    assert manager.set_audit("fixture-skill", "pass", owner="alice")
    assert manager.update_skill(
        "fixture-skill",
        {"name": "renamed-fixture", "version": "2.0.0", "procedure": ["Read revised fixture"]},
        owner="alice",
    )
    assert manager.set_audit("renamed-fixture", "pass", owner="alice")
    assert manager.read_skill_reference(
        "renamed-fixture", skill_history.HISTORY_NAME, owner="alice",
    ) is None

    app = FastAPI()
    monkeypatch.setattr(skills_routes, "get_current_user", lambda req: req.headers["x-owner"])
    app.include_router(skills_routes.setup_skills_routes(manager))
    path = "/api/skills/renamed-fixture/revisions"
    with TestClient(app) as client:
        alice = {"x-owner": "alice"}
        bob = {"x-owner": "bob"}
        assert client.get(path, headers=bob).status_code == 404
        before = client.get(path, headers=alice).json()
        old = before["revisions"][0]
        assert old["version"] == "1.0.0" and "markdown" not in old
        preview = f"{path}/{old['id']}"
        assert client.get(preview, headers=bob).status_code == 404
        assert "Read original fixture" in client.get(preview, headers=alice).json()["markdown"]
        restore = f"{preview}/restore"
        assert client.post(restore, headers=bob, json={
            "expected_current_revision": before["current_revision"],
        }).status_code == 404

        assert manager.update_skill("renamed-fixture", {"description": "Another edit"}, owner="alice")
        assert client.post(restore, headers=alice, json={
            "expected_current_revision": before["current_revision"],
        }).status_code == 409
        current = client.get(path, headers=alice).json()
        restored = client.post(restore, headers=alice, json={
            "expected_current_revision": current["current_revision"],
        })
        assert restored.status_code == 200 and restored.json()["status"] == "draft"
        assert client.get(path, headers=alice).json()["current_revision"] == restored.json()["current_revision"]

    newest = manager.load(owner="alice")[0]
    assert newest["name"] == "renamed-fixture"
    assert newest["procedure"] == ["Read original fixture"]
    assert newest["version"] == "1.0.0"
    assert newest["source"] == "learned" and newest["owner"] == "alice"
    assert newest["uses"] == 1 and newest["audit_verdict"] is None
    assert manager.load(owner="bob") == []


def test_bundle_cannot_supply_its_own_revision_history(tmp_path):
    import pytest
    from services.memory.skill_importer import SkillImportError

    manager = SkillsManager(str(tmp_path))
    with pytest.raises(SkillImportError, match="reserved"):
        manager.import_bundle_from_files({
            "SKILL.md": "---\nname: bundle-fixture\ndescription: Local fixture\n---\n# Procedure\n- Read fixture\n",
            skill_history.HISTORY_NAME: "[]",
        }, owner="alice")
    assert manager.load(owner="alice") == []
    assert not list(tmp_path.rglob(skill_history.HISTORY_NAME))


def test_history_retention_ignores_confidence_only_updates(tmp_path, monkeypatch):
    manager = SkillsManager(str(tmp_path))
    monkeypatch.setattr(skill_history, "MAX_REVISIONS", 2)
    manager.add_skill(name="fixture", procedure=["Step 0"], owner="alice")
    assert manager.update_skill("fixture", {"confidence": 0.9}, owner="alice")
    assert manager.skill_revisions("fixture", owner="alice")["revisions"] == []
    for index in range(1, 4):
        assert manager.update_skill("fixture", {"procedure": [f"Step {index}"]}, owner="alice")
    rows = manager.skill_revisions("fixture", owner="alice")["revisions"]
    assert len(rows) == 2
    assert "Step 2" in manager.read_skill_revision("fixture", rows[0]["id"], owner="alice")["markdown"]
    assert "Step 1" in manager.read_skill_revision("fixture", rows[1]["id"], owner="alice")["markdown"]


def test_concurrent_restore_for_the_same_current_revision_has_one_winner(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    manager = SkillsManager(str(tmp_path))
    manager.add_skill(name="fixture", procedure=["Initial step"], owner="alice")
    assert manager.update_skill("fixture", {"procedure": ["Revised step"]}, owner="alice")
    plan = manager.skill_revisions("fixture", owner="alice")
    revision = plan["revisions"][0]["id"]

    def restore(_):
        view = SkillsManager(str(tmp_path))
        try:
            view.restore_skill_revision("fixture", revision, plan["current_revision"], owner="alice")
            return "restored"
        except skill_history.RevisionConflict:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(restore, range(2))) == ["conflict", "restored"]
    assert manager.load(owner="alice")[0]["procedure"] == ["Initial step"]
