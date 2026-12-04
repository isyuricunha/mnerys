"""The Docker profiles select Mnerys, while keeping an explicit image pin."""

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


@pytest.mark.parametrize("profile", PROFILES)
def test_native_compose_resolves_default_and_explicit_image(profile, tmp_path):
    docker = shutil.which("docker")
    if not docker:
        pytest.skip("Docker Compose CLI is not installed")
    # Use an empty config and never render the operator's .env or pull images.
    env_file = tmp_path / "compose-test.env"
    env_file.touch()
    env = {"HOME": str(tmp_path), "DOCKER_CONFIG": str(tmp_path)}
    cli = [docker, "compose"]
    version = subprocess.run([*cli, "version"], cwd=tmp_path, env=env,
                             capture_output=True, text=True, timeout=10)
    if version.returncode != 0:
        pytest.skip("Docker Compose plugin is not available")
    command = [*cli, "-p", "mnerys-test", "--env-file", str(env_file),
               "-f", str(ROOT / profile), "config", "--images", "odysseus"]
    for override in (None, "mnerys:test-local"):
        config_env = env if override is None else {**env, "ODYSSEUS_IMAGE": override}
        result = subprocess.run(command, cwd=tmp_path, env=config_env,
                                capture_output=True, text=True, timeout=20)
        assert result.returncode == 0, result.stderr
        assert (override or DEFAULT_IMAGE) in result.stdout.splitlines()
        assert "ghcr.io/odysseus-dev/odysseus:latest" not in result.stdout.splitlines()
