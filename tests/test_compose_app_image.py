"""The Docker profiles select Mnerys, while keeping an explicit image pin."""

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
PROFILES = ("docker-compose.yml", "docker-compose.gpu-amd.yml", "docker-compose.gpu-nvidia.yml")
DEFAULT_IMAGE = "ghcr.io/isyuricunha/mnerys:v0"


@pytest.mark.parametrize("profile", PROFILES)
def test_mnerys_is_the_compose_app_image_default(profile):
    compose = yaml.safe_load((ROOT / profile).read_text(encoding="utf-8"))
    service = compose["services"]["odysseus"]
    assert service["image"] == "${ODYSSEUS_IMAGE:-" + DEFAULT_IMAGE + "}"
    assert service["build"] == "."


@pytest.fixture
def _compose_render(tmp_path):
    standalone = os.getenv("MNERYS_COMPOSE_BINARY")
    docker = shutil.which("docker")
    if standalone:
        cli = [str(Path(standalone).resolve(strict=True))]
    elif docker:
        cli = [docker, "compose"]
    else:
        pytest.skip("Docker Compose CLI is not installed")

    # Never use the operator's .env, Docker config or daemon. Both plugin and
    # standalone upstream Compose can resolve the files without an engine.
    env_file = tmp_path / "compose-test.env"
    env = {
        "HOME": str(tmp_path),
        "DOCKER_CONFIG": str(tmp_path),
        "DOCKER_HOST": f"unix://{tmp_path / 'no-docker.sock'}",
    }
    version = subprocess.run([*cli, "version"], cwd=tmp_path, env=env,
                             capture_output=True, text=True, timeout=10)
    if version.returncode != 0 and not standalone:
        pytest.skip("Docker Compose plugin is not available")
    assert version.returncode == 0, version.stderr

    def render(*files, variables=None, project="mnerys-test"):
        env_file.write_text(
            "".join(f"{key}={value}\n" for key, value in (variables or {}).items()), encoding="utf-8",
        )
        command = [*cli, "-p", project, "--env-file", str(env_file)]
        for file in files:
            command.extend(["-f", str(ROOT / file)])
        result = subprocess.run(
            [*command, "config", "--format", "json"], cwd=tmp_path, env=env,
            capture_output=True, text=True, timeout=20,
        )
        assert result.returncode == 0, result.stderr
        assert "ODYSSEUS_TTS_CACHE_MAX_BYTES" not in result.stderr
        return json.loads(result.stdout)

    return render


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize("custom", (False, True), ids=("default", "explicit"))
def test_native_compose_renders_local_install_contract(profile, custom, _compose_render):
    variables = {
        "APP_PORT": "17011",
        "CHROMADB_HOST_PORT": "18100",
        "NTFY_HOST_PORT": "18091",
        "SEARXNG_HOST_PORT": "18080",
        "ODYSSEUS_IMAGE": "mnerys:test-local",
        "ODYSSEUS_TTS_CACHE_MAX_BYTES": "0",
    } if custom else {}
    rendered = _compose_render(profile, variables=variables)
    services = rendered["services"]
    app = services["odysseus"]
    assert app["image"] == ("mnerys:test-local" if custom else DEFAULT_IMAGE)
    expected_environment = {
        "ODYSSEUS_TTS_CACHE_MAX_BYTES": "0" if custom else "",
        "AUTH_ENABLED": "true",
        "LOCALHOST_BYPASS": "false",
        "CHROMADB_PORT": "8000",
        "SEARXNG_INSTANCE": "http://searxng:8080",
    }
    assert expected_environment.items() <= app["environment"].items()
    assert app["depends_on"]["searxng"]["condition"] == "service_healthy"
    assert app["depends_on"]["chromadb"]["condition"] == "service_started"
    assert any(mount["target"] == "/app/data" and mount["type"] == "bind" for mount in app["volumes"])
    assert not any(mount["target"] == "/var/run/docker.sock" for mount in app["volumes"])
    bindings = {
        "odysseus": ("APP_PORT", "7011", 7000),
        "chromadb": ("CHROMADB_HOST_PORT", "8100", 8000),
        "ntfy": ("NTFY_HOST_PORT", "8091", 80),
        "searxng": ("SEARXNG_HOST_PORT", "8080", 8080),
    }
    for name, (env, default, service_port) in bindings.items():
        port, = services[name]["ports"]
        assert (port["host_ip"], int(port["target"]), str(port["published"])) == (
            "127.0.0.1", service_port, variables.get(env, default),
        )
    # Use Compose's own normalization and merge instead of guessing whether
    # a standalone file preserves the optional GPU additions.
    for gpu in ("amd", "nvidia"):
        if profile == f"docker-compose.gpu-{gpu}.yml":
            assert rendered == _compose_render("docker-compose.yml", f"docker/gpu.{gpu}.yml", variables=variables)


def test_compose_rehearsal_keeps_project_volumes_and_host_paths_distinct(tmp_path, _compose_render):
    def render(project, slot, port):
        root = tmp_path / slot
        return _compose_render(
            "docker-compose.yml", project=project, variables={
                "APP_DATA_DIR": str(root / "data"),
                "APP_LOGS_DIR": str(root / "logs"),
                "APP_PORT": str(port),
                "CHROMADB_HOST_PORT": str(port + 1),
                "NTFY_HOST_PORT": str(port + 2),
                "SEARXNG_HOST_PORT": str(port + 3),
            },
        )

    def binds(config):
        return {
            mount["target"]: Path(mount["source"]).relative_to(tmp_path)
            for mount in config["services"]["odysseus"]["volumes"]
            if mount["type"] == "bind"
        }

    candidate = render("mnerys-candidate-test", "candidate", 17011)
    restored = render("mnerys-restore-test", "restored", 17021)
    for config, project, slot, first_port in (
        (candidate, "mnerys-candidate-test", "candidate", 17011),
        (restored, "mnerys-restore-test", "restored", 17021),
    ):
        assert config["name"] == project
        assert binds(config) == {
            "/app/data": Path(slot, "data"),
            "/app/logs": Path(slot, "logs"),
            "/app/.ssh": Path(slot, "data", "ssh"),
            "/app/.cache/huggingface": Path(slot, "data", "huggingface"),
            "/app/.local": Path(slot, "data", "local"),
        }
        volumes = config["volumes"]
        assert {key: volume["name"] for key, volume in volumes.items()} == {
            key: f"{project}_{key}" for key in ("chromadb-data", "searxng-data", "ntfy-cache")
        }
        assert all(not volume.get("external") for volume in volumes.values())
        for offset, service in enumerate(("odysseus", "chromadb", "ntfy", "searxng")):
            port, = config["services"][service]["ports"]
            assert port["host_ip"] == "127.0.0.1"
            assert int(port["published"]) == first_port + offset

    # A unique project cannot protect a shared host bind (or host port).
    accidentally_shared = render("mnerys-unsafe-test", "candidate", 17011)
    assert binds(accidentally_shared) == binds(candidate)
    assert accidentally_shared["services"]["odysseus"]["ports"] == candidate["services"]["odysseus"]["ports"]
    assert accidentally_shared["volumes"] != candidate["volumes"]
