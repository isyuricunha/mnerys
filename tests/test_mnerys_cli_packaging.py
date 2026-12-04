"""M3 packaging acceptance: the mnerys console script installs cleanly.

Builds the mnerys-cli wheel and sdist with uv, installs the wheel into a
fresh user-level venv outside the repository, and runs the installed
entry point. Nothing here touches the preview or any real server.
"""

import email
from email.message import Message
import os
import re
import shutil
import subprocess
import sys
import tarfile
import uuid
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PACKAGE_DIR = REPO / "packages" / "mnerys-cli"


def _run(args, cwd, *, check=True, env=None):
    merged = dict(os.environ)
    merged.pop("PYTHONPATH", None)
    if env:
        merged.update(env)
    return subprocess.run(
        args, cwd=cwd, capture_output=True, text=True, timeout=300, env=merged,
        check=check,
    )


@pytest.fixture(scope="module")
def built_distributions(tmp_path_factory):
    uv = shutil.which("uv")
    if not uv:
        pytest.skip("uv is required for packaging acceptance")
    out = tmp_path_factory.mktemp("dist")
    # Bare `uv build` builds the wheel from the sdist, which would compare
    # two builds from the same source archive and miss omitted source files.
    for kind in ("--wheel", "--sdist"):
        _run([uv, "build", kind, "--out-dir", str(out)], PACKAGE_DIR)
    files = sorted(out.iterdir())
    wheels = [p for p in files if p.suffix == ".whl"]
    sources = [p for p in files if p.name.endswith((".tar.gz", ".zip"))]
    assert wheels and sources, f"build produced: {[p.name for p in files]}"
    return wheels[0], sources[0]


def _fresh_venv(root: Path) -> Path:
    venv = root / f"venv-{uuid.uuid4().hex[:8]}"
    _run([sys.executable, "-m", "venv", str(venv)], root)
    bin_dir = venv / ("Scripts" if os.name == "nt" else "bin")
    return bin_dir


def test_wheel_and_sdist_are_produced(built_distributions):
    wheel, sdist = built_distributions
    assert wheel.name.endswith(".whl")
    assert sdist.name.endswith((".tar.gz", ".zip"))


def test_fresh_userlevel_install_exposes_mnerys(tmp_path, built_distributions):
    wheel, _sdist = built_distributions
    bin_dir = _fresh_venv(tmp_path)
    pip = bin_dir / ("pip" + (".exe" if os.name == "nt" else ""))
    _run([str(pip), "install", "--no-deps", str(wheel)], tmp_path)
    entry = bin_dir / ("mnerys" + (".exe" if os.name == "nt" else ""))
    assert entry.is_file(), f"console script missing: {entry}"
    version = _run([str(entry), "--version"], tmp_path, check=False)
    assert version.returncode == 0, f"stderr: {version.stderr!r}"
    assert version.stdout.strip().startswith("mnerys ")
    help_out = _run([str(entry), "--help"], tmp_path)
    assert "connect" in help_out.stdout and "chat" in help_out.stdout
    bare = _run([str(entry)], tmp_path)
    assert bare.returncode == 0 and "usage" in bare.stdout.lower()


def test_remote_only_install_brings_no_server_stack(tmp_path, built_distributions):
    """The CLI wheel must not drag the web/db/scheduler stack along."""
    wheel, _sdist = built_distributions
    bin_dir = _fresh_venv(tmp_path)
    exe = bin_dir / ("python.exe" if os.name == "nt" else "python")
    uv = shutil.which("uv")
    assert uv is not None  # The wheel build already requires uv.
    _run([uv, "pip", "install", "--python", str(exe), str(wheel)], tmp_path)
    site_packages = Path(_run(
        [str(exe), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], tmp_path,
    ).stdout.strip())
    installed = {p.name for p in site_packages.iterdir() if p.is_dir()}
    assert "mnerys_cli" in installed
    assert "httpx" in installed
    for optional_dependency in ("fastapi", "uvicorn", "sqlalchemy", "pydantic", "textual"):
        assert optional_dependency not in installed
    (license_file,) = site_packages.glob("mnerys_cli-*.dist-info/licenses/LICENSE")
    assert license_file.read_bytes() == (REPO / "LICENSE").read_bytes()
    # The installed module must not import the repository tree.
    probe = _run(
        [str(exe), "-c",
         ("import mnerys_cli.client, mnerys_cli.async_client; "
          "from pathlib import Path; import sys; "
          "assert Path(mnerys_cli.client.__file__).is_relative_to(sys.prefix)")],
        tmp_path,
    )
    assert probe.returncode == 0, probe.stderr


def test_installed_tui_reports_corrupt_profile_without_overwriting_it(
    tmp_path, built_distributions,
):
    wheel, _sdist = built_distributions
    bin_dir = _fresh_venv(tmp_path)
    python = bin_dir / ("python.exe" if os.name == "nt" else "python")
    _run([str(python), "-m", "pip", "install", "--no-deps", str(wheel)], tmp_path)
    config_home = tmp_path / "config"
    env = {
        "APPDATA": str(config_home),
        "HOME": str(config_home),
        "XDG_CONFIG_HOME": str(config_home),
    }
    profiles_file = Path(_run(
        [str(python), "-c",
         "from mnerys_cli.config import config_dir; print(config_dir() / 'profiles.json')"],
        tmp_path, env=env,
    ).stdout.strip())
    assert profiles_file.is_relative_to(config_home)
    profiles_file.parent.mkdir(parents=True)
    corrupt_json = b'{"profiles":'
    profiles_file.write_bytes(corrupt_json)

    entry = bin_dir / ("mnerys.exe" if os.name == "nt" else "mnerys")
    result = _run([str(entry), "tui"], tmp_path, check=False, env=env)

    assert result.returncode == 3, result.stderr
    assert not result.stdout
    assert result.stderr.strip() == "mnerys: The mnerys configuration file is not readable JSON"
    assert profiles_file.read_bytes() == corrupt_json


def test_clean_uninstall_removes_the_console_script(tmp_path, built_distributions):
    wheel, _sdist = built_distributions
    bin_dir = _fresh_venv(tmp_path)
    pip = bin_dir / ("pip" + (".exe" if os.name == "nt" else ""))
    _run([str(pip), "install", "--no-deps", str(wheel)], tmp_path)
    entry = bin_dir / ("mnerys" + (".exe" if os.name == "nt" else ""))
    _run([str(pip), "uninstall", "-y", "mnerys-cli"], tmp_path)
    assert not entry.exists(), "console script survived the uninstall"


# ---------------------------------------------------------------------------
# Unified version policy: the release tag is the only version authority.
# ---------------------------------------------------------------------------


def _wheel_core_metadata(wheel: Path) -> Message:
    with zipfile.ZipFile(wheel) as archive:
        metadata_name = next(
            name for name in archive.namelist()
            if name.endswith(".dist-info/METADATA")
        )
        return email.message_from_bytes(archive.read(metadata_name))


def _sdist_pkginfo(sdist: Path) -> Message:
    with tarfile.open(sdist) as archive:
        member = next(
            entry for entry in archive.getmembers()
            if entry.isfile()
            and entry.name.count("/") == 1
            and entry.name.endswith("/PKG-INFO")
        )
        reader = archive.extractfile(member)
        assert reader is not None
        return email.message_from_bytes(reader.read())


def test_wheel_and_sdist_metadata_agree(built_distributions):
    wheel, sdist = built_distributions
    wheel_metadata = _wheel_core_metadata(wheel)
    sdist_metadata = _sdist_pkginfo(sdist)
    assert wheel_metadata["Name"] == sdist_metadata["Name"] == "mnerys-cli"
    assert wheel_metadata["Version"] == sdist_metadata["Version"]
    assert wheel_metadata["Requires-Python"] == sdist_metadata["Requires-Python"] == ">=3.11"


def _assert_wheel_license(wheel: Path, expected: bytes) -> None:
    metadata = _wheel_core_metadata(wheel)
    assert metadata["License-Expression"] == "AGPL-3.0-only"
    assert metadata.get_all("License-File") == ["LICENSE"]
    with zipfile.ZipFile(wheel) as archive:
        (license_name,) = [
            name for name in archive.namelist()
            if name.endswith(".dist-info/licenses/LICENSE")
        ]
        assert archive.read(license_name) == expected


def test_distributions_include_the_canonical_license(built_distributions):
    wheel, sdist = built_distributions
    expected = (REPO / "LICENSE").read_bytes()
    metadata = _sdist_pkginfo(sdist)
    assert metadata["License-Expression"] == "AGPL-3.0-only"
    assert metadata.get_all("License-File") == ["LICENSE"]
    with tarfile.open(sdist) as archive:
        (member,) = [
            entry for entry in archive.getmembers()
            if entry.isfile() and entry.name.split("/")[1:] == ["LICENSE"]
        ]
        stream = archive.extractfile(member)
        assert stream is not None
        assert stream.read() == expected
    _assert_wheel_license(wheel, expected)


def test_repository_tree_builds_are_identifiable_development_builds(
    built_distributions,
):
    """A build from the working tree must never claim a released version.

    Except when the checkout IS a release tag: then the exact tag version is
    the truth (the release workflow builds at the tag, and CI re-runs on
    tags must stay green).
    """
    _wheel, sdist = built_distributions
    version = _sdist_pkginfo(sdist)["Version"]
    exact_tag = _git_exact_tag()
    if exact_tag is not None:
        # At a release tag the build carries the exact version (without the
        # tag's 'v' prefix), except when the working tree is dirty: then
        # setuptools-scm emits a clearly marked next-dev build with the
        # tag's commit, which never claims the released number.
        dirty_dev = re.match(
            r"^\d+\.\d+\.\d+\.dev\d+\+g[0-9a-f]+\.d\d{8}$", version,
        )
        assert version == exact_tag[1:] or dirty_dev, (
            f"at the release tag {exact_tag} the build must carry exactly "
            f"that version or a marked dirty dev build, got {version!r}"
        )
        return
    assert re.match(r"^\d+\.\d+\.\d+\.dev\d+\+g[0-9a-f]+", version), (
        f"a build from the repository tree must be a development build, got {version!r}"
    )


def _git_exact_tag() -> str | None:
    """The release tag sitting exactly on HEAD, or None."""
    result = _run(
        ["git", "describe", "--tags", "--exact-match", "HEAD"],
        REPO, check=False,
    )
    candidate = result.stdout.strip() if result.returncode == 0 else ""
    return candidate if re.fullmatch(r"v\d+\.\d+\.\d+", candidate) else None


def _wheel_package_files(wheel: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(wheel) as archive:
        package_entries = [
            entry for entry in archive.infolist()
            if not entry.is_dir() and entry.filename.startswith("mnerys_cli/")
        ]
        names = [entry.filename for entry in package_entries]
        assert names and len(names) == len(set(names))
        return {entry.filename: archive.read(entry) for entry in package_entries}


def _wheel_install_contract(wheel: Path) -> tuple[str, tuple[str, ...], bytes]:
    with zipfile.ZipFile(wheel) as archive:
        (wheel_name,) = [
            name for name in archive.namelist() if name.endswith(".dist-info/WHEEL")
        ]
        (entry_points_name,) = [
            name for name in archive.namelist() if name.endswith(".dist-info/entry_points.txt")
        ]
        metadata = email.message_from_bytes(archive.read(wheel_name))
        return (
            metadata["Root-Is-Purelib"],
            tuple(metadata.get_all("Tag", [])),
            archive.read(entry_points_name),
        )


def test_sdist_rebuilds_the_same_install_contract_without_git(built_distributions, tmp_path):
    """The published source archive must rebuild a complete equivalent wheel."""
    wheel, sdist = built_distributions
    uv = shutil.which("uv")
    if not uv:
        pytest.skip("uv is required for packaging acceptance")
    extracted = tmp_path / "sdist-root"
    with tarfile.open(sdist) as archive:
        try:
            archive.extractall(extracted, filter="data")
        except TypeError:  # Python without the extraction filter API
            archive.extractall(extracted)
    project = next(extracted.iterdir())
    assert not (project / ".git").exists()
    out = tmp_path / "rebuilt"
    _run([uv, "build", "--wheel", "--out-dir", str(out)], project)
    (rebuilt_wheel,) = out.glob("*.whl")
    rebuilt = _wheel_core_metadata(rebuilt_wheel)
    source = _sdist_pkginfo(sdist)
    assert rebuilt["Name"] == source["Name"] == "mnerys-cli"
    assert rebuilt["Version"] == source["Version"]
    assert rebuilt["Requires-Python"] == source["Requires-Python"] == ">=3.11"
    _assert_wheel_license(rebuilt_wheel, (REPO / "LICENSE").read_bytes())
    direct = _wheel_core_metadata(wheel)
    for field in ("Requires-Dist", "Provides-Extra"):
        assert sorted(rebuilt.get_all(field, [])) == sorted(direct.get_all(field, []))
    purelib, tags, entry_points = _wheel_install_contract(wheel)
    assert purelib == "true" and tags == ("py3-none-any",)
    assert b"mnerys = mnerys_cli.cli:main" in entry_points
    assert _wheel_install_contract(rebuilt_wheel) == (purelib, tags, entry_points)

    expected_files = _wheel_package_files(wheel)
    actual_files = _wheel_package_files(rebuilt_wheel)
    assert actual_files.keys() == expected_files.keys()
    changed_files = sorted(name for name, content in expected_files.items() if actual_files[name] != content)
    assert not changed_files, f"sdist rebuilt different package files: {changed_files}"


def test_reinstall_preserves_profiles_and_tokens(built_distributions, tmp_path):
    """Upgrading the package must keep profiles, tokens and credentials."""
    wheel, _sdist = built_distributions
    bin_dir = _fresh_venv(tmp_path)
    pip = bin_dir / ("pip" + (".exe" if os.name == "nt" else ""))
    config_root = tmp_path / "xdg-config"
    env = {
        "XDG_CONFIG_HOME": str(config_root),
        "MNERYS_ENDPOINT": "",
        "MNERYS_TOKEN": "",
    }
    _run([str(pip), "install", "--no-deps", str(wheel)], tmp_path, env=env)
    # Create the profile the same way the CLI's own storage layer does.
    from mnerys_cli import config as cli_config

    original_env = {k: os.environ.get(k) for k in env}
    os.environ["XDG_CONFIG_HOME"] = str(config_root)
    try:
        cli_config.save_profile("default", "http://127.0.0.1:9", "tok-upgrade-check")
        profiles_file, creds = cli_config._paths(None)
    finally:
        for key, value in original_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    token_path = next((creds / "v2").glob("*.token"))
    assert token_path.read_text(encoding="utf-8") == "tok-upgrade-check"

    _run(
        [str(pip), "install", "--no-deps", "--force-reinstall", str(wheel)],
        tmp_path, env=env,
    )
    assert profiles_file.is_file(), "profiles.json did not survive the upgrade"
    assert token_path.read_text(encoding="utf-8") == "tok-upgrade-check", (
        "the stored API token did not survive the upgrade"
    )
    version = _run([str(bin_dir / "mnerys"), "--version"], tmp_path, env=env)
    assert version.returncode == 0, f"stderr: {version.stderr!r}"
    assert version.stdout.strip().startswith("mnerys ")


def test_tui_extra_is_optional_and_declared(built_distributions):
    """Textual ships only behind the [tui] extra, never as a hard dependency."""
    wheel, _sdist = built_distributions
    with zipfile.ZipFile(wheel) as archive:
        metadata_name = next(
            name for name in archive.namelist()
            if name.endswith(".dist-info/METADATA")
        )
        message = email.message_from_bytes(archive.read(metadata_name))
    requires = message.get_all("Requires-Dist") or []
    tui_markers = [
        line for line in requires
        if line.startswith("textual") and "extra == 'tui'" in line
    ]
    assert tui_markers, f"no textual extra marker in: {requires}"
    hard_textual = [
        line for line in requires
        if line.startswith("textual") and line not in tui_markers
    ]
    assert not hard_textual, "textual leaked into the base dependencies"


def test_tui_without_the_extra_fails_with_the_install_hint(
    built_distributions, tmp_path,
):
    wheel, _sdist = built_distributions
    bin_dir = _fresh_venv(tmp_path)
    pip = bin_dir / ("pip" + (".exe" if os.name == "nt" else ""))
    env = {
        "XDG_CONFIG_HOME": str(tmp_path / "xdg-config"),
        "MNERYS_ENDPOINT": "http://127.0.0.1:9",
        "MNERYS_TOKEN": "",
    }
    _run([str(pip), "install", "--no-deps", str(wheel)], tmp_path, env=env)
    result = _run(
        [str(bin_dir / "mnerys"), "tui"], tmp_path, env=env, check=False,
    )
    assert result.returncode == 3, f"stderr: {result.stderr!r}"
    assert "mnerys-cli[tui]" in result.stderr


def test_tui_boots_from_the_installed_wheel(built_distributions, tmp_path):
    """The installed wheel's TUI runs headless, independent of the repo."""
    wheel, _sdist = built_distributions
    bin_dir = _fresh_venv(tmp_path)
    exe = bin_dir / ("python.exe" if os.name == "nt" else "python")
    uv = shutil.which("uv")
    assert uv is not None  # The wheel build already requires uv.
    _run([uv, "pip", "install", "--python", str(exe), f"mnerys-cli[tui] @ {wheel.as_uri()}"], tmp_path)
    probe = tmp_path / "tui_probe.py"
    probe.write_text(
        """\
import asyncio

import httpx

from mnerys_cli.async_client import AsyncGatewayClient
from mnerys_cli.tui.app import MnerysTui
from textual.widgets import Static


def handler(request):
    path = request.url.path
    if path == "/api/health":
        body = {"status": "ok"}
    elif path.endswith("models"):
        body = {"models": [{"id": "m1"}]}
    else:
        body = {"agents": [{"id": "chat"}]}
    return httpx.Response(
        200, json=body, request=httpx.Request("GET", "http://g.test"),
    )


async def main():
    client = AsyncGatewayClient(
        "http://g.test", "t", transport=httpx.MockTransport(handler),
    )
    try:
        app = MnerysTui(client, "http://g.test")
        async with app.run_test(size=(100, 30)) as pilot:
            texts = ""
            for _ in range(40):
                await pilot.pause(0.05)
                texts = " | ".join(str(s.render()) for s in app.query(Static))
                if "connected · connection: unnamed" in texts:
                    print("TUI-OK")
                    return
        raise AssertionError(f"never connected: {texts}")
    finally:
        await client.close()


asyncio.run(main())
""",
        encoding="utf-8",
    )
    result = _run(
        [str(exe), str(probe)], tmp_path,
        env={"MNERYS_ENDPOINT": "", "MNERYS_TOKEN": ""},
    )
    assert result.returncode == 0, f"stderr: {result.stderr[-2000:]!r}"
    assert "TUI-OK" in result.stdout


def test_verify_script_matches_the_tag_or_fails(tmp_path):
    """The release verifier accepts an exact tag and rejects any drift."""
    import io

    script = REPO / "scripts" / "verify_cli_release.py"
    dist = tmp_path / "dist"
    dist.mkdir()

    wheel_path = dist / "mnerys_cli-0.14.1-py3-none-any.whl"
    with zipfile.ZipFile(wheel_path, "w") as archive:
        archive.writestr(
            "mnerys_cli-0.14.1.dist-info/METADATA",
            "Metadata-Version: 2.1\nName: mnerys-cli\nVersion: 0.14.1\n",
        )
    sdist_path = dist / "mnerys_cli-0.14.1.tar.gz"
    with tarfile.open(sdist_path, "w:gz") as archive:
        pkginfo = io.BytesIO(
            b"Metadata-Version: 1.0\nName: mnerys-cli\nVersion: 0.14.1\n",
        )
        info = tarfile.TarInfo("mnerys_cli-0.14.1/PKG-INFO")
        info.size = pkginfo.getbuffer().nbytes
        archive.addfile(info, pkginfo)

    ok = _run(
        [sys.executable, str(script), "--tag", "v0.14.1", "--dist-dir", str(dist)],
        tmp_path,
    )
    assert ok.returncode == 0, ok.stderr

    drift = _run(
        [sys.executable, str(script), "--tag", "v9.9.9", "--dist-dir", str(dist)],
        tmp_path, check=False,
    )
    assert drift.returncode == 1, f"drift was accepted: {drift.stdout!r}"

    bad_tag = _run(
        [sys.executable, str(script), "--tag", "not-a-tag", "--dist-dir", str(dist)],
        tmp_path, check=False,
    )
    assert bad_tag.returncode == 1, "non-release tags must be rejected"

@pytest.mark.parametrize("name_field", ["Name: unrelated-package\n", ""])
def test_verify_script_rejects_sdist_without_the_expected_distribution_name(
    tmp_path, name_field,
):
    import io

    wheel_path = tmp_path / "mnerys_cli-0.14.1-py3-none-any.whl"
    with zipfile.ZipFile(wheel_path, "w") as archive:
        archive.writestr(
            "mnerys_cli-0.14.1.dist-info/METADATA",
            "Metadata-Version: 2.1\nName: mnerys-cli\nVersion: 0.14.1\n",
        )
    sdist_path = tmp_path / "mnerys_cli-0.14.1.tar.gz"
    with tarfile.open(sdist_path, "w:gz") as archive:
        pkginfo = f"Metadata-Version: 2.1\n{name_field}Version: 0.14.1\n".encode()
        info = tarfile.TarInfo("mnerys_cli-0.14.1/PKG-INFO")
        info.size = len(pkginfo)
        archive.addfile(info, io.BytesIO(pkginfo))

    outcome = _run([
        sys.executable, str(REPO / "scripts" / "verify_cli_release.py"),
        "--tag", "v0.14.1", "--dist-dir", str(tmp_path), "--require-sdist",
    ], tmp_path, check=False)
    assert outcome.returncode == 1
    assert "sdist PKG-INFO Name" in outcome.stderr
    assert "verified:" not in outcome.stdout
