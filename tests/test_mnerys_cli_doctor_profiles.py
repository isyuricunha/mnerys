"""Doctor reports malformed saved profiles without using their contents."""

import json

import pytest

from mnerys_cli import cli, commands, config


@pytest.mark.parametrize("document", [
    {"active": ["private-fixture-value"], "profiles": {}},
    {"active": "work", "profiles": ["private-fixture-value"]},
    {"active": "work", "profiles": {"work": "private-fixture-value"}},
    {"active": "work", "profiles": {"work": {"endpoint": ["private-fixture-value"]}}},
])
def test_doctor_rejects_a_malformed_saved_profile(
    document, monkeypatch, tmp_path, capsys,
):
    monkeypatch.setattr(config, "config_dir", lambda: tmp_path)
    monkeypatch.setattr(commands, "distribution_version", lambda: "1.0.0")
    monkeypatch.delenv("MNERYS_ENDPOINT", raising=False)
    monkeypatch.delenv("MNERYS_TOKEN", raising=False)
    profile = tmp_path / config.PROFILES_FILE
    stored = json.dumps(document).encode()
    profile.write_bytes(stored)

    def unexpected_gateway(*args, **kwargs):
        pytest.fail("Malformed profile must not initiate Gateway diagnostics")

    monkeypatch.setattr(commands, "GatewayClient", unexpected_gateway)
    assert cli.main(["doctor"]) == 1

    captured = capsys.readouterr()
    assert "The mnerys configuration file is malformed" in captured.out
    assert "doctor: OK" not in captured.out
    assert "private-fixture-value" not in captured.out + captured.err
    assert captured.err == ""
    assert profile.read_bytes() == stored
