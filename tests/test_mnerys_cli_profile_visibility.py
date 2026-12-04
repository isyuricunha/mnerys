"""Installed profile selection preserves native account-scoped model visibility."""

import json
import subprocess

from tests.helpers.accounts import new_fixture_password
from tests.test_mcp_native_live import _native_app
from tests.test_mnerys_cli_live_gateway import _profile_env, live_env


def test_installed_profile_selector_reads_only_the_selected_accounts_routes(live_env, tmp_path):
    owner = {"username": "catalog-first-owner", "password": new_fixture_password()}
    other = {"username": "catalog-second-owner", "password": new_fixture_password()}
    entry = live_env["entry"]

    def invoke(*args, selected=None, secret=None):
        env = _profile_env(tmp_path)
        if selected is not None:
            env["MNERYS_PROFILE"] = selected
        return subprocess.run(
            [entry, *args], cwd=tmp_path, env=env, timeout=20,
            capture_output=True, text=True, input=secret + "\n" if secret else None,
        )

    with _native_app(entry, tmp_path / "first-gateway") as (web, _, endpoint):
        assert web.post("/api/auth/setup", json=owner).status_code == 200
        assert web.post("/api/auth/login", json=owner).status_code == 200

        registered = web.post("/api/model-endpoints", data={
            "name": "Private catalog fixture", "base_url": "http://127.0.0.1:9/v1",
            "endpoint_kind": "local", "container_local": "true", "skip_probe": "true",
            "shared": "false", "pinned_models": json.dumps(["fixture-private-route"]),
        })
        assert registered.status_code == 200
        expected = web.get("/api/v1/models").json()["models"]
        assert [record["id"] for record in expected] == ["fixture-private-route"]
        assert expected[0]["endpoint_id"]
        first_grant = web.post("/api/tokens", data={"name": "First CLI fixture", "profile": "chat"})
        assert first_grant.status_code == 200
        first_token = first_grant.json()["token"]

        def save(name, url, token):
            result = invoke(
                "connect", "--profile", name, "--endpoint", url,
                "--token-stdin", "--verify", secret=token,
            )
            assert result.returncode == 0
            assert token not in result.stdout + result.stderr

        save("first", endpoint, first_token)

        # Another isolated Gateway has a separate account and no configured model.
        with _native_app(entry, tmp_path / "second-gateway") as (second, _, second_url):
            assert second.post("/api/auth/setup", json=other).status_code == 200
            assert second.post("/api/auth/login", json=other).status_code == 200
            assert second.get("/api/v1/models").json() == {"models": []}
            grant = second.post("/api/tokens", data={"name": "Second CLI fixture", "profile": "chat"})
            assert grant.status_code == 200
            save("second", second_url, grant.json()["token"])

            def catalog(result):
                assert result.returncode == 0
                return json.loads(result.stdout)

            assert catalog(invoke("models", "list", "--json")) == []
            assert catalog(invoke("models", "list", "--json", selected="first")) == expected
            assert catalog(invoke("models", "list", "--json", "--profile", "second", selected="first")) == []
            doctor = invoke("doctor", selected="first")
            assert doctor.returncode == 0
            assert "gateway profile: first\n" in doctor.stdout
            assert "gateway auth: OK (1 models visible)" in doctor.stdout
            second_log = tmp_path / "second-gateway" / "app.log"

            def catalog_requests():
                return second_log.read_text(encoding="utf-8").count('"GET /api/v1/models ')

            requests = catalog_requests()
            assert requests > 0
            invalid = invoke("models", "list", "--json", selected="unknown-fixture")
            assert invalid.returncode == 3
            assert not invalid.stdout
            assert "is not configured" in invalid.stderr
            assert catalog_requests() == requests
            assert catalog(invoke("models", "list", "--json")) == []

            # The environment selector never chooses connect's write target.
            configured = invoke("connect", "--endpoint", second_url, selected="first")
            assert configured.returncode == 0
            assert "Profile 'default' configured" in configured.stdout
            assert catalog(invoke("models", "list", "--json", selected="first")) == expected
