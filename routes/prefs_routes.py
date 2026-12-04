"""User preferences API — per-user key/value store backed by a JSON file."""
import json
from typing import Optional
from fastapi import APIRouter, HTTPException, Request
from core.atomic_io import atomic_write_json, store_transaction
from src.auth_helpers import get_current_user
from src.constants import USER_PREFS_FILE

PREFS_FILE = USER_PREFS_FILE
_ONBOARDING_KEY = "gateway_onboarding_v1"
_FOREGROUND_POLICY_KEYS = (
    "foreground_fallback_enabled",
    "foreground_model_fallbacks",
)


def _load():
    """Load the raw prefs file (internal use only)."""
    try:
        with open(PREFS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save(prefs):
    atomic_write_json(PREFS_FILE, prefs, indent=2)


def _load_for_user(user: Optional[str] = None) -> dict:
    """Load preferences for a specific user."""
    prefs = _prefs_for_user(_load(), user)
    prefs.pop(_ONBOARDING_KEY, None)
    return prefs


def _prefs_for_user(all_prefs: dict, user: Optional[str]) -> dict:
    users = all_prefs.get("_users")
    if isinstance(users, dict):
        if user is None:
            # Auth disabled — return first user's prefs for backward compat
            prefs = dict(next(iter(users.values()), {}))
            prefs.pop(_ONBOARDING_KEY, None)
            # Foreground fallback consent is never borrowed from a named
            # owner. Auth-disabled operation has a separate flat/root opt-in
            # that remains inert when authentication is enabled again.
            for key in _FOREGROUND_POLICY_KEYS:
                prefs.pop(key, None)
                if key in all_prefs:
                    prefs[key] = all_prefs[key]
            return prefs
        prefs = users.get(user, {})
        return dict(prefs) if isinstance(prefs, dict) else {}
    # A legacy flat store belongs only to auth-disabled single-user mode.
    # Copying it into the first named user's new `_users` record during an
    # auth transition would silently transfer another user's preferences and,
    # critically, foreground fallback consent. Named owners therefore start
    # with an empty record and must write their own preferences explicitly.
    return {key: value for key, value in all_prefs.items() if key != _ONBOARDING_KEY} if user is None else {}


@store_transaction(lambda: PREFS_FILE)
def _save_for_user(user: Optional[str], prefs: dict):
    """Save preferences without letting legacy snapshots replace onboarding."""
    all_prefs = _load_strict()
    replacement = {key: value for key, value in prefs.items() if key not in {_ONBOARDING_KEY, "_users"}}
    if user is not None and _ONBOARDING_KEY in (current := _prefs_for_user(all_prefs, user)):
        replacement[_ONBOARDING_KEY] = current[_ONBOARDING_KEY]
    _write_for_user(all_prefs, user, replacement)


def _write_for_user(all_prefs: dict, user: Optional[str], prefs: dict):
    if user is None:
        # Auth disabled. If the store is already multi-user (e.g. auth was
        # turned off on a deployment that previously ran multi-user), writing
        # `prefs` flat would overwrite the whole `_users` map and destroy every
        # other user's preferences. Instead write back into the same (first)
        # slot _load_for_user(None) reads from, preserving the others.
        users = all_prefs.get("_users")
        if isinstance(users, dict):
            first_key = next(iter(users), None)
            if first_key is not None:
                existing_named = users.get(first_key)
                existing_named = (
                    dict(existing_named)
                    if isinstance(existing_named, dict)
                    else {}
                )
                named_protected = {
                    key: existing_named[key]
                    for key in (*_FOREGROUND_POLICY_KEYS, _ONBOARDING_KEY)
                    if key in existing_named
                }
                users[first_key] = {
                    key: value
                    for key, value in prefs.items()
                    if key not in _FOREGROUND_POLICY_KEYS
                }
                users[first_key].update(named_protected)
                for key in _FOREGROUND_POLICY_KEYS:
                    if key in prefs:
                        all_prefs[key] = prefs[key]
                _save(all_prefs)
                return
        _save(prefs)
        return
    if not isinstance(all_prefs.get("_users"), dict):
        # Preserve the flat single-user object as inert legacy data while
        # creating the first named-owner namespace. In particular, historical
        # fallback values must not be deleted or copied into the new owner.
        all_prefs = dict(all_prefs)
        all_prefs["_users"] = {}
    all_prefs["_users"][user] = prefs
    _save(all_prefs)



def _load_strict() -> dict:
    """Do not overwrite an unreadable or malformed preferences store."""
    try:
        with open(PREFS_FILE, "r", encoding="utf-8") as handle:
            snapshot = json.load(handle)
    except FileNotFoundError:
        return {}
    if not isinstance(snapshot, dict) or ("_users" in snapshot and not isinstance(snapshot["_users"], dict)):
        raise ValueError("Invalid preference store")
    return snapshot


def _named_preferences(snapshot: dict, owner: str) -> dict:
    prefs = snapshot.get("_users", {}).get(owner, {})
    if not isinstance(prefs, dict):
        raise ValueError("Invalid owner preference record")
    return dict(prefs)


def _progress_for_account(prefs: dict, created: float):
    from math import isfinite
    from src.onboarding_progress import OnboardingProgress

    value = prefs.get(_ONBOARDING_KEY)
    if value is None:
        return OnboardingProgress()
    if not isinstance(value, dict):
        raise ValueError("Invalid onboarding record")
    epoch = value.get("account_created")
    if type(epoch) not in (int, float) or not isfinite(epoch) or epoch <= 0 or epoch > created:
        raise ValueError("Invalid onboarding account lifetime")
    if epoch < created:
        return OnboardingProgress()  # A reused username does not inherit the old record.
    return OnboardingProgress.from_storage(value.get("progress"))


def read_onboarding_for_owner(owner: str, created: float):
    if not isinstance(owner, str) or not owner:
        raise ValueError("Owner required for onboarding")
    return _progress_for_account(_named_preferences(_load_strict(), owner), created)


@store_transaction(lambda: PREFS_FILE)
def update_onboarding_for_owner(owner: str, created: float, **transition):
    if not isinstance(owner, str) or not owner:
        raise ValueError("Owner required for onboarding")
    snapshot = _load_strict()
    prefs = _named_preferences(snapshot, owner)
    current = _progress_for_account(prefs, created)
    following = current.transition(**transition)
    if following != current:
        prefs[_ONBOARDING_KEY] = {"account_created": created, "progress": following.to_storage()}
        _write_for_user(snapshot, owner, prefs)
    return following


@store_transaction(lambda: PREFS_FILE)
def mutate_raw_preferences(change):
    """Apply an existing whole-file maintenance transform under the same lock."""
    snapshot = _load_strict()
    result = change(snapshot)
    if result:
        _save(snapshot)
    return result


@store_transaction(lambda: PREFS_FILE)
def set_user_preference(user: Optional[str], key: str, value):
    if key in {_ONBOARDING_KEY, "_users"}:
        raise HTTPException(400, "This preference is reserved")
    snapshot = _load_strict()
    prefs = _prefs_for_user(snapshot, user)
    prefs[key] = value
    _write_for_user(snapshot, user, prefs)
    return value


@store_transaction(lambda: PREFS_FILE)
def merge_user_preferences(user: Optional[str], imported: dict) -> None:
    """Restore only supplied public keys against the latest persisted preferences."""
    snapshot = _load_strict()
    if user is not None:
        prefs = _named_preferences(snapshot, user)
    else:
        first_owner = next(iter(snapshot.get("_users", {})), None)
        if first_owner is not None:
            _named_preferences(snapshot, first_owner)  # Legacy ownerless writes still use this slot.
        prefs = _prefs_for_user(snapshot, None)
    updates = {key: value for key, value in imported.items() if key not in {_ONBOARDING_KEY, "_users"}}
    if updates:
        prefs.update(updates)
        _write_for_user(snapshot, user, prefs)


def setup_prefs_routes():
    router = APIRouter(prefix="/api/prefs", tags=["preferences"])

    @router.get("")
    async def get_all_prefs(request: Request):
        user = get_current_user(request)
        return _load_for_user(user)

    @router.get("/{key}")
    async def get_pref(request: Request, key: str):
        user = get_current_user(request)
        prefs = _load_for_user(user)
        return {"key": key, "value": prefs.get(key)}

    @router.put("/{key}")
    def set_pref(request: Request, key: str, body: dict):
        user = get_current_user(request)
        try:
            value = set_user_preference(user, key, body.get("value"))
        except (OSError, ValueError):
            raise HTTPException(503, "Preferences are unavailable") from None
        return {"key": key, "value": value}

    return router
