"""Profile and credential storage for the mnerys CLI.

Profiles are plain JSON in the platform user configuration directory; the
credential (API token) lives in a separate file with restrictive
permissions. Tokens are never echoed, logged or written into shell
history by the CLI itself.
"""

from contextlib import contextmanager
import json
import os
import re
import sys
from tempfile import NamedTemporaryFile
from uuid import uuid4
from pathlib import Path

from mnerys_cli.errors import ConfigError

CONFIG_DIR_NAME = "mnerys"
PROFILES_FILE = "profiles.json"
PROFILES_LOCK = "profiles.lock"
CREDENTIALS_DIR = "credentials"
_MANAGED_CREDENTIALS = "v2"
_CREDENTIAL_ID = re.compile(r"[0-9a-f]{32}")


def config_dir() -> Path:
    """Platform-appropriate user configuration directory."""
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "mnerys"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "mnerys"
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "mnerys"


def _mkdir_private(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        path.chmod(0o700)
    except OSError:
        pass  # Windows does not honor POSIX modes; permissions are ACL-based.


def profile_paths() -> tuple[Path, Path]:
    root = config_dir()
    _mkdir_private(root)
    creds = root / CREDENTIALS_DIR
    _mkdir_private(creds)
    return root / PROFILES_FILE, creds


def load_profiles(root: Path | None = None) -> dict:
    profiles_file, _creds = _paths(root)
    if not profiles_file.is_file():
        return {"active": None, "profiles": {}}
    try:
        data = json.loads(profiles_file.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        raise ConfigError("The mnerys configuration file is not readable JSON") from exc
    if not isinstance(data, dict):
        raise ConfigError("The mnerys configuration file is malformed")
    active = data.setdefault("active", None)
    profiles = data.setdefault("profiles", {})
    if ((active is not None and not isinstance(active, str))
            or not isinstance(profiles, dict)
            or any(
                not isinstance(entry, dict)
                or (entry.get("endpoint") is not None and not isinstance(entry["endpoint"], str))
                for entry in profiles.values()
            )):
        raise ConfigError("The mnerys configuration file is malformed")
    return data


def _paths(root: Path | None) -> tuple[Path, Path]:
    if root is not None:
        return root / PROFILES_FILE, root / CREDENTIALS_DIR
    return profile_paths()


def active_profile_name(profiles: dict, explicit: str | None) -> str | None:
    return explicit or os.environ.get("MNERYS_PROFILE") or profiles.get("active")


def _endpoint_entry(profiles: dict, profile: str | None) -> tuple[str, str | None, dict | None]:
    if endpoint := os.environ.get("MNERYS_ENDPOINT"):
        return endpoint, None, None
    name = active_profile_name(profiles, profile)
    if not name:
        raise ConfigError(
            "No profile selected. Run 'mnerys connect' first, "
            "or set MNERYS_ENDPOINT/MNERYS_TOKEN",
        )
    entry = (profiles.get("profiles") or {}).get(name)
    if not entry:
        raise ConfigError(f"Profile {name!r} is not configured")
    endpoint = entry.get("endpoint")
    if not endpoint:
        raise ConfigError(f"Profile {name!r} has no endpoint")
    return endpoint, name, entry


def resolve_endpoint_url(profiles: dict, profile: str | None) -> str:
    """Read the configured URL without opening its credential."""
    return _endpoint_entry(profiles, profile)[0]


def resolve_endpoint(profiles: dict, profile: str | None) -> tuple[str, str | None]:
    """Return (endpoint, token) for the selected profile with env overrides."""
    endpoint, name, entry = _endpoint_entry(profiles, profile)
    token = os.environ.get("MNERYS_TOKEN")
    if entry is None or name is None:
        return endpoint, token
    return endpoint, token or _read_credential(name, entry, profiles["profiles"])


def _managed_credential_path(creds: Path, identifier: object) -> Path | None:
    if not isinstance(identifier, str) or not _CREDENTIAL_ID.fullmatch(identifier):
        return None
    return creds / _MANAGED_CREDENTIALS / (identifier + ".token")


def _read_credential(profile: str, entry: dict, entries: dict) -> str | None:
    _, creds = _paths(None)
    managed = "credential_id" in entry
    if managed:
        identifier = entry["credential_id"]
        if identifier is None:
            return None  # Explicitly anonymous; never try a stale legacy file.
        path = _managed_credential_path(creds, identifier)
        if path is None:
            raise ConfigError("The saved profile credential reference is invalid; reconnect this profile")
    else:
        legacy_name = _credential_name(profile)
        if any(other != profile and isinstance(value, dict) and "credential_id" not in value
               and _credential_name(other).casefold() == legacy_name.casefold()
               for other, value in entries.items()):
            raise ConfigError("Ambiguous legacy credentials; reconnect the affected profile")
        path = creds / legacy_name
    try:
        token = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        if managed:
            raise ConfigError("The saved profile credential is missing; reconnect this profile") from None
        return None
    except (OSError, UnicodeError):
        raise ConfigError("The mnerys profile credential could not be read") from None
    if managed and not token:
        raise ConfigError("The saved profile credential is empty; reconnect this profile")
    return token or None


def _credential_name(profile: str) -> str:
    return profile.replace("/", "_").replace("\\", "_") + ".token"


@contextmanager
def _profile_write_lock(root: Path):
    """Serialize cooperating CLI writers using a stable, private lock file."""
    # Never unlink the lock file: another writer may already have it open.
    try:
        fd = os.open(root / PROFILES_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        raise ConfigError("Could not open the Mnerys profile writer lock") from None

    try:
        try:
            if sys.platform == "win32":
                import msvcrt

                # Lock byte zero, including when the lock file is empty.
                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError:
            raise ConfigError("Could not lock the Mnerys profiles for writing") from None

        try:
            yield
        finally:
            if sys.platform == "win32":
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass  # Closing the handle also releases its byte lock.
    finally:
        os.close(fd)


def save_profile(
    name: str,
    endpoint: str,
    token: str | None,
    root: Path | None = None,
) -> None:
    if not name or not endpoint:
        raise ConfigError("connect requires --profile and --endpoint")
    try:
        profiles_file, creds = _paths(root)
        _mkdir_private(profiles_file.parent)
        _mkdir_private(creds)
    except OSError:
        raise ConfigError("Could not open the Mnerys profile directory") from None
    with _profile_write_lock(profiles_file.parent):
        _save_profile_locked(name, endpoint, token, root, profiles_file, creds)


def _save_profile_locked(
    name: str,
    endpoint: str,
    token: str | None,
    root: Path | None,
    profiles_file: Path,
    creds: Path,
) -> None:
    profiles = load_profiles(root)
    entries = profiles["profiles"]
    if not isinstance(entries, dict):
        raise ConfigError("The mnerys profiles are malformed")
    previous = entries.get(name)
    previous_path = _managed_credential_path(
        creds, previous.get("credential_id") if isinstance(previous, dict) else None,
    )
    token = token.strip() if token else ""
    identifier = uuid4().hex if token else None
    token_path = _managed_credential_path(creds, identifier)
    entries[name] = {"endpoint": endpoint.rstrip("/"), "credential_id": identifier}
    profiles["active"] = name
    try:
        if token_path is not None:
            _mkdir_private(token_path.parent)
            _write_atomic(token_path, token)
        _write_atomic(profiles_file, json.dumps(profiles, indent=2, sort_keys=True) + "\n")
    except OSError:
        _discard(token_path)
        raise ConfigError("Could not save the Mnerys profile; the old profile was kept") from None

    # Legacy files may belong to more than one historical spelling. Do not
    # delete them; new entries never fall back to them. A managed credential
    # belongs to the old immutable profile snapshot and can now be retired.
    _discard(previous_path)


def _write_atomic(path: Path, text: str) -> None:
    temp_path = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
            temp_path = Path(handle.name)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        temp_path = None
    finally:
        _discard(temp_path)


def _discard(path: Path | None) -> None:
    if path is not None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass  # Never remove the new profile due to a retired-file cleanup issue.


def describe_root() -> Path:
    return config_dir()
