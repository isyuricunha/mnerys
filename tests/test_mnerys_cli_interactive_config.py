"""Configuration errors on the default terminal entry point."""

import sys

from mnerys_cli import cli, config


def test_bare_terminal_reports_invalid_profile_without_rewriting_it(
    monkeypatch, tmp_path, capsys,
):
    for name in ("APPDATA", "HOME", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.delenv("MNERYS_ENDPOINT", raising=False)
    monkeypatch.delenv("MNERYS_TOKEN", raising=False)
    profile = config.config_dir() / "profiles.json"
    assert profile.is_relative_to(tmp_path)
    profile.parent.mkdir(parents=True)
    corrupt_json = b'{"profiles":'
    profile.write_bytes(corrupt_json)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    status = cli.main([])
    captured = capsys.readouterr()

    assert status == 3
    assert captured.out == ""
    assert captured.err == "mnerys: The mnerys configuration file is not readable JSON\n"
    assert profile.read_bytes() == corrupt_json
