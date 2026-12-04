"""The mnerys command implementations.

Every command is a thin adapter over the shared Gateway API. No command
creates its own agent engine, policy or approval authority.
"""

import argparse
import getpass
import json
import os
import re
import subprocess
import sys
import stat
import time
from pathlib import Path

import httpx

from mnerys_cli.version import distribution_version
from mnerys_cli.client import GatewayClient
from mnerys_cli.config import (
    ConfigError as ProfileConfigError,
)
from mnerys_cli.config import (
    active_profile_name,
    load_profiles,
    resolve_endpoint,
    resolve_endpoint_url,
    save_profile,
)
from mnerys_cli.errors import (
    AuthError,
    Cancelled,
    ConfigError,
    MnerysCliError,
    UsageError,
)

# ---------------------------------------------------------------------------
# connect
# ---------------------------------------------------------------------------

def cmd_connect(args: argparse.Namespace) -> int:
    endpoint = args.endpoint or os.environ.get("MNERYS_ENDPOINT")
    if not endpoint:
        raise UsageError("connect requires --endpoint (or MNERYS_ENDPOINT)")
    endpoint = _normalized_gateway_base(endpoint)
    if args.token_stdin:
        # An explicit credential source wins even when it supplies no token.
        token = sys.stdin.readline().strip() or None
    elif args.token is not None:
        token = args.token.strip() or None
    else:
        token = os.environ.get("MNERYS_TOKEN") or None
        if not token and sys.stdin.isatty():
            try:
                token = getpass.getpass("Gateway token (leave empty for none): ")
            except (EOFError, KeyboardInterrupt):
                raise Cancelled("interrupted") from None
    count = None
    if args.verify:
        with GatewayClient(endpoint, token, timeout=10) as client:
            count = client.verify_connection()
    save_profile(args.profile, endpoint, token)
    print(f"Profile '{args.profile}' configured for {endpoint}")
    if count is not None:
        print(f"Gateway v1 connection verified ({count} models visible); no inference run.")
    return 0


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------

def cmd_doctor(args: argparse.Namespace) -> int:
    problems: list[str] = []
    try:
        cli_version = distribution_version()
    except MnerysCliError as exc:
        problems.append(str(exc))
        cli_version = "unavailable"
    print(f"mnerys cli version: {cli_version}")
    print(f"python: {sys.version.split()[0]} on {sys.platform}")
    try:
        profiles = load_profiles()
    except ProfileConfigError as exc:
        problems.append(str(exc))
        profiles = {"active": None, "profiles": {}}
    environment_override = bool(os.environ.get("MNERYS_ENDPOINT"))
    profile = active_profile_name(profiles, args.profile)
    label = "environment override" if environment_override else _terminal_text(str(profile or "(none)"))
    print(f"gateway profile: {label}")
    if not profile and not environment_override:
        problems.append("no profile configured; run 'mnerys connect'")
    client = None
    try:
        # Verify the configured origin before opening a stored credential.
        endpoint = _normalized_gateway_base(resolve_endpoint_url(profiles, args.profile))
        _, token = resolve_endpoint(profiles, args.profile)
        print(f"endpoint: {endpoint}")
        client = GatewayClient(endpoint, token)
        status, _body = client.health()
        if status == 0:
            problems.append("could not reach the configured Gateway")
        else:
            print(f"health: HTTP {status}")
        if status not in (0, 200):
            problems.append(f"endpoint health returned HTTP {status}")
        if status == 200:
            try:
                count = client.verify_connection()
                print(f"gateway auth: OK ({count} models visible)")
                if getattr(args, "server_build", False):
                    reported = client.reported_server_build()
                    if not reported:
                        print("server build: unavailable")
                    if "version" in reported:
                        print(f"server version: {reported['version']}")
                    if "build" in reported and reported["build"] != reported.get("version"):
                        print(f"server build: {reported['build']}")
                    if "source_commit" in reported:
                        print(f"server source: {reported['source_commit'][:12]}")
            except AuthError:
                problems.append("Gateway rejected the configured credential")
            except MnerysCliError:
                problems.append("The endpoint did not confirm the Gateway v1 model catalog")
    except (ProfileConfigError, ConfigError, UsageError) as exc:
        problems.append(str(exc))
    except MnerysCliError:
        problems.append("Gateway diagnostics could not be completed")
    finally:
        if client is not None:
            client.close()
    if problems:
        print("problems:")
        for problem in problems:
            print(f"  - {problem}")
        return 3 if problems[0].startswith("no profile") else 1
    print("doctor: OK")
    return 0


# ---------------------------------------------------------------------------
# discovery
# ---------------------------------------------------------------------------

def cmd_model_health(args: argparse.Namespace) -> int:
    if args.endpoint_id is not None or args.image_capable:
        raise UsageError("Endpoint and image capability filters apply only to 'models list'")
    _require_profile(args)
    with _client_for(args) as client:
        result = client.provider_observations()
    if args.json:
        print(json.dumps(result, ensure_ascii=True, indent=2))
        return 0
    for row in result["accounts"]:
        cooldown = row["cooldown_seconds_remaining"]
        remaining = f" ({cooldown}s backoff remaining)" if cooldown else ""
        print(f"{row['account_fingerprint']}  {row['state']}{remaining}")
    if not result["accounts"]:
        print("No recent provider observations for this account.")
    print("Recent observations only. No provider probe or quota check was run.")
    return 0


def _discover(args: argparse.Namespace, kind: str) -> int:
    _require_profile(args)
    with _client_for(args) as client:
        items = getattr(client, f"{kind}")()
    if kind == "models":
        endpoint_id = getattr(args, "endpoint_id", None)
        if endpoint_id is not None:
            items = [item for item in items if isinstance(item, dict) and item.get("endpoint_id") == endpoint_id]
        if getattr(args, "image_capable", False):
            items = [item for item in items if isinstance(item, dict) and item.get("image_input_cached") is True]
    if args.json:
        print(json.dumps(items, ensure_ascii=True, indent=2))
        return 0
    for item in items:
        if kind == "tools":
            if isinstance(item, str):
                print(_terminal_text(item))
        elif isinstance(item, dict):
            name = item.get("id") or item.get("name") or ""
            host = f"  ({item['host']})" if kind == "models" and item.get("host") else ""
            reference = f"  [endpoint: {item['endpoint_id']}]" if kind == "models" and item.get("endpoint_id") else ""
            modes = ", ".join(item.get("modes", ())) if kind == "agents" else ""
            print(_terminal_text(str(name) + host + reference + (f"  [modes: {modes}]" if modes else "")))
    return 0


# ---------------------------------------------------------------------------
# reasoning — one authenticated Gateway preference, shared by all clients
# ---------------------------------------------------------------------------

def cmd_reasoning(args: argparse.Namespace) -> int:
    _require_profile(args)
    with _client_for(args) as client:
        result = (
            client.set_reasoning(args.level)
            if args.level is not None else client.reasoning()
        )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print("Reasoning effort: " + result["effort"])
        print("Scope: account · Chat, Utility, Research · Web, CLI, TUI")
        print("Unsupported provider levels are omitted or mapped only when documented.")
    return 0


# ---------------------------------------------------------------------------
# onboarding — account progress, not a provider or permission test
# ---------------------------------------------------------------------------

def _terminal_text(value: str, *, multiline: bool = False) -> str:
    return "".join(char for char in value if char.isprintable() or (multiline and char in "\n\t"))


def _cmd_sessions_search(args: argparse.Namespace) -> int:
    query = (args.session_id or "").strip()
    if not query or len(query) > 160 or any(not c.isprintable() for c in query):
        raise UsageError("Provide search text of at most 160 printable characters")
    if (args.offset is not None or args.name is not None or args.model is not None
            or args.endpoint_id is not None or args.cwd is not None or args.clear_cwd
            or args.reasoning is not None or args.clear_reasoning or args.expected_revision is not None):
        raise UsageError("Search accepts only the query, profile, limit, and JSON output options")
    limit = 20 if args.limit is None else args.limit
    if not 1 <= limit <= 50:
        raise UsageError("Search limit must be 1–50")
    _require_profile(args)
    with _client_for(args) as client:
        result = client.search_sessions(query, limit=limit, archived=args.archived)
    if args.json:
        print(json.dumps(result, ensure_ascii=True, indent=2))
        return 0
    for hit in result["results"]:
        print(_terminal_text(f"{hit['session_id']}  {hit['session_name']}  [{hit['role']}]"))
        print(_terminal_text(hit["content_snippet"]))
    if not result["results"] and not result["partial"]:
        print("No saved messages match.")
    if result["partial"]:
        print("More matches may exist. Refine the phrase to narrow the search.")
    return 0


def cmd_sessions(args: argparse.Namespace) -> int:
    if args.view == "search":
        return _cmd_sessions_search(args)
    if args.archived:
        raise UsageError("--archived is only for 'sessions search'")
    if (args.view not in {"list", "new", "archived"}) != (args.session_id is not None):
        raise UsageError("Only show, settings, edit, export, link, archive and restore take a conversation ID")
    if args.session_id and not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", args.session_id):
        raise UsageError("Invalid conversation ID")
    if args.view != "show" and (args.limit is not None or args.offset is not None):
        raise UsageError("History pagination is only for 'sessions show'")
    limit, offset = 50 if args.limit is None else args.limit, 0 if args.offset is None else args.offset
    if not 1 <= limit <= 500 or offset < 0:
        raise UsageError("History requires a limit from 1–500 and a nonnegative offset")
    patch = {key: value for key, value in {
        "name": args.name, "model": args.model, "endpoint_id": args.endpoint_id,
        "cwd": "" if args.clear_cwd else args.cwd,
        "reasoning_effort": "" if args.clear_reasoning else args.reasoning,
    }.items() if value is not None}
    if args.view == "new":
        if args.clear_cwd or "reasoning_effort" in patch or args.expected_revision is not None:
            raise UsageError("Use --name, --model, --endpoint-id or --cwd with 'mnerys sessions new'")
        for option, value, maximum in (
            ("--name", args.name, 200), ("--model", args.model, 256),
            ("--endpoint-id", args.endpoint_id, 128), ("--cwd", args.cwd, 4096),
        ):
            if value is not None and (not value.strip() or len(value) > maximum):
                raise UsageError(f"{option} requires a nonblank value of at most {maximum} characters")
    elif args.view in {"archive", "restore"}:
        if patch or (args.expected_revision is not None and args.expected_revision < 0):
            raise UsageError("Provide only the conversation ID and an optional reviewed revision")
    elif args.view != "edit" and (patch or args.expected_revision is not None):
        raise UsageError("Changes are only supported by 'mnerys sessions edit' or 'mnerys sessions new'")
    if args.view == "edit":
        if not patch or args.expected_revision is not None and args.expected_revision < 0:
            raise UsageError("Provide at least one setting to edit and a valid revision if specified")
        for option, value in (("--name", args.name), ("--model", args.model), ("--endpoint-id", args.endpoint_id)):
            if value is not None and not value.strip():
                raise UsageError(f"{option} requires a nonblank value")
        if args.cwd is not None and (
            not args.cwd.strip() or len(args.cwd) > 4096 or any(ord(char) < 32 for char in args.cwd)
        ):
            raise UsageError("--cwd requires a nonblank directory without control characters (at most 4096 characters). "
                             "Use --clear-cwd to remove the saved directory.")
    _require_profile(args)
    with _client_for(args) as client:
        if args.view == "new":
            result = client.create_session(**patch)
        elif args.view == "export":
            result = client.session_export(args.session_id)
        elif args.view == "link":
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", args.session_id):
                raise UsageError("Invalid conversation ID for a Web link")
            url = _normalized_gateway_base(client.endpoint) + "/#conversation=" + args.session_id
            confirmed = client.session_settings(args.session_id)
            if confirmed.get("id") != args.session_id:
                raise MnerysCliError("Gateway did not confirm the saved conversation")
            result = {"url": url}
        elif args.view == "settings":
            result = client.session_settings(args.session_id)
        elif args.view == "edit":
            revision = args.expected_revision
            if revision is None:
                revision = client.session_settings(args.session_id).get("revision")
            if revision is not None:
                patch["expected_revision"] = revision
            result = client.edit_session(args.session_id, **patch)
        elif args.view in {"archive", "restore"}:
            revision = args.expected_revision
            if revision is None:
                revision = client.session_settings(args.session_id).get("revision")
            result = client.set_session_archived(
                args.session_id, archived=args.view == "archive", expected_revision=revision,
            )
        elif args.view == "show":
            result = client.session_history(args.session_id, limit=limit, offset=offset)
        else:
            sessions = client.sessions(archived=True) if args.view == "archived" else client.sessions()
            if not isinstance(sessions, list):
                raise MnerysCliError("Gateway returned an invalid conversation list")
            result = {"sessions": [
                {key: row.get(key) for key in ("id", "name", "model", "mode")}
                for row in sessions if isinstance(row, dict) and isinstance(row.get("id"), str)
            ]}
    if args.json or args.view == "export":
        print(json.dumps(result, ensure_ascii=True, indent=2))
        return 0
    if args.view == "link":
        print(result["url"])
    elif args.view == "new":
        print("Created conversation: " + result["id"])
        print("Continue with: mnerys chat --session " + result["id"] + " MESSAGE")
    elif args.view in {"archive", "restore"}:
        print(("Archived conversation: " if result["archived"] else "Restored conversation: ") + result["id"])
    elif args.view in {"settings", "edit"}:
        for key, value in result.items():
            if key != "cwd":
                print(_terminal_text(f"{key}: {value if value is not None else 'not set'}"))
        directory = result.get("cwd", "not reported")
        print(_terminal_text(f"cwd (Gateway): {directory if directory is not None else 'no saved directory selected'}"))
    elif args.view == "show":
        entry = result["session"]
        title = _terminal_text(str(entry.get("name") or entry.get("id")))
        print(title + (" [Archived, read-only]" if entry.get("archived") is True else ""))
        for row in result["history"]:
            role = _terminal_text(row["role"])
            content = _terminal_text(row["content"], multiline=True)
            print(f"{role}: {content}")
        if not result["history"]:
            if result["total"] == 0:
                print("No saved messages.")
            else:
                print("No visible messages on this page.")
                if result["offset"] >= result["total"]:
                    latest = max(result["total"] - result["limit"], 0)
                    print(f"Latest available page: use --offset {latest}.")
        if result["has_more_after"]:
            print(f"More history: use --offset {result['offset'] + result['limit']}.")
    else:
        for row in result["sessions"]:
            print(_terminal_text(f"{row['id']}  {row.get('name') or ''}  {row.get('model') or ''}").rstrip())
        if not result["sessions"]:
            print("No archived conversations." if args.view == "archived" else "No saved conversations.")
    return 0


def _normalized_gateway_base(endpoint: str) -> str:
    """Validate a base before printing, storing or appending a Gateway path."""
    try:
        if (not isinstance(endpoint, str)
                or any(char in endpoint for char in "?#\\")
                or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in endpoint)):
            raise ValueError
        parsed = httpx.URL(endpoint)
        if (parsed.scheme not in {"http", "https"} or not parsed.host
                or parsed.userinfo or parsed.query or parsed.fragment):
            raise ValueError
        return str(parsed).rstrip("/")
    except (httpx.InvalidURL, ValueError):
        raise UsageError("Provide an HTTP(S) Gateway base URL without credentials, query or fragment") from None


def _turn_web_link(endpoint: str, turn_id: str) -> str:
    return _normalized_gateway_base(endpoint) + "/turns/" + turn_id


def _watch_saved_turn(client: GatewayClient, turn_id: str, *, seconds: int, live: bool = False) -> dict:
    deadline = time.monotonic() + seconds
    view, cursor, preview_chars = None, 0, 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0 and view is not None:
            if preview_chars:
                print(file=sys.stderr)
            return {**view, "timed_out": True}
        try:
            view = client.saved_turn_view(
                turn_id, timeout=max(0.05, min(5.0, remaining)),
                **({"after_text": cursor} if live else {}),
            )
        except MnerysCliError as exc:
            if preview_chars:
                print(file=sys.stderr)
            if isinstance(exc, AuthError):
                raise AuthError("Gateway refused access to this saved turn.") from None
            raise MnerysCliError(
                "Could not confirm the saved turn status. You can watch the same turn again "
                "without rerunning it."
            ) from None
        if live:
            cursor = view.pop("next_after_text")
            preview = view.pop("preview")
            if preview and preview_chars < 32768:
                if not preview_chars:
                    print("Live preview (incomplete):", file=sys.stderr)
                chunk = preview[:32768 - preview_chars]
                preview_chars += len(chunk)
                print(_terminal_text(chunk, multiline=True), end="", file=sys.stderr, flush=True)
                if preview_chars >= 32768:
                    print("\n[Preview limit reached.]", file=sys.stderr, flush=True)
        if view["status"] != "running":
            if preview_chars:
                print(file=sys.stderr)
            return {**view, "timed_out": False}
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(2.0, remaining))


def cmd_turns(args: argparse.Namespace) -> int:
    if args.action == "list":
        if args.turn_id is not None:
            raise UsageError("Use --session to list turns in an exact conversation")
    elif not isinstance(args.turn_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", args.turn_id):
        raise UsageError("Use an exact turn ID")
    if (args.action in {"cancel", "list"}) != (args.session is not None) or (
        args.session and not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", args.session)
    ):
        raise UsageError("List and cancel require the exact conversation ID with --session")
    if (args.action != "replay" and args.after is not None) or (
        args.action not in {"list", "replay"} and args.limit is not None
    ):
        raise UsageError("--after applies only to replay; --limit applies to list or replay")
    wait = getattr(args, "wait", None)
    live = getattr(args, "live", False)
    if live and (args.action != "watch" or args.json):
        raise UsageError("--live applies only to the human-readable watch output")
    if args.action != "watch" and wait is not None:
        raise UsageError("--wait only applies to watching a saved turn")
    if wait is not None and not 1 <= wait <= 300:
        raise UsageError("Use a watch duration from 1 to 300 seconds")
    after = args.after if args.after is not None else 0
    if args.action == "list":
        limit = args.limit if args.limit is not None else 25
        if not 1 <= limit <= 100:
            raise UsageError("Use a list limit between 1 and 100")
    else:
        limit = args.limit if args.limit is not None else 100
        if not 0 <= after <= 10_000_000 or not 1 <= limit <= 500:
            raise UsageError("Use a valid replay cursor and a limit between 1 and 500")
    if args.action == "link":
        endpoint = resolve_endpoint_url(load_profiles(), args.profile)
        result = {"url": _turn_web_link(endpoint, args.turn_id)}
    else:
        with _client_for(args) as client:
            if args.action == "list":
                result = client.session_turns(args.session, limit=limit)
            elif args.action == "watch":
                if not args.json:
                    print("Watching this saved turn (Ctrl-C stops watching only).", file=sys.stderr)
                result = _watch_saved_turn(client, args.turn_id, seconds=wait or 120, live=live)
            elif args.action == "replay":
                result = client.replay_turn_page(args.turn_id, after=after, limit=limit)
            else:
                if args.action == "cancel":
                    reply = client.cancel_turn(args.turn_id, args.session)
                    if not isinstance(reply, dict) or reply.get("turn_id") != args.turn_id or reply.get("status") != "cancelled":
                        raise MnerysCliError("Gateway did not confirm cancellation")
                    result = {"turn_id": args.turn_id, "status": "cancelled", "effects": "unknown"}
                else:
                    result = client.turn_snapshot(args.turn_id)
    if args.json:
        print(json.dumps(result, ensure_ascii=True, indent=2))
    elif args.action == "link":
        print(result["url"])
    elif args.action == "list":
        for item in result["turns"]:
            print(_terminal_text(f"{item['turn_id']}  {item['status']}  {item['created_at'] or ''}".rstrip()))
    elif args.action == "watch":
        print(_terminal_text(f"Status: {result['status']}"))
        if result["status"] == "interrupted":
            print("Effects could not be confirmed. Verify what happened before trying again.")
        if result["text"]:
            print(_terminal_text(result["text"], multiline=True))
        if result["timed_out"]:
            print("Stopped watching. The turn was not cancelled.")
    elif args.action == "replay":
        for event in result["events"]:
            text = event["payload"].get("text") if event["kind"] in {"message.delta", "message.final"} else None
            prefix = f"{event['sequence']}  " + _terminal_text(event["kind"])
            print(prefix + ("  " + _terminal_text(text, multiline=True) if isinstance(text, str) else ""))
        print(f"Replay ended at sequence {result['last_sequence']}.")
    else:
        for key, value in result.items():
            print(_terminal_text(f"{key}: {value if value is not None else 'not set'}"))
    return 0


def cmd_approvals(args: argparse.Namespace) -> int:
    if (args.view == "show") != (args.approval_id is not None):
        raise UsageError("Only 'mnerys approvals show' takes an approval ID")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", args.session) or (
        args.approval_id and not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", args.approval_id)
    ):
        raise UsageError("Invalid conversation or approval ID")
    _require_profile(args)
    with _client_for(args) as client:
        result = (client.approval_preview(args.session, args.approval_id) if args.view == "show"
                  else {"approvals": client.session_approvals(args.session)})
    if args.json:
        print(json.dumps(result, ensure_ascii=True, indent=2))
        return 0
    for row in result.get("approvals", [result]):
        print(_terminal_text(f"{row['approval_id']}  {row.get('status')}  {row.get('tool_name') or 'tool'}"))
        if args.view == "show" and row.get("effects"):
            print(_terminal_text("Effects: " + ", ".join(row["effects"])))
    if result.get("approvals") == []:
        print("No saved approvals.")
    if args.view == "show" and result.get("decision_channel") is None:
        print("Read-only history. This approval can no longer be decided.")
    else:
        print("Read-only. Review the full action and decide as the interactive owner in Web.")
    return 0


def cmd_onboarding(args: argparse.Namespace) -> int:
    if (args.action == "review") != (args.step is not None):
        raise UsageError("Only 'mnerys onboarding review' takes a checklist step")
    expected = args.expected_revision
    if expected is not None and (args.action == "status" or not 0 <= expected < (1 << 53)):
        raise UsageError("--expected-revision requires a checklist change and a valid revision")
    _require_profile(args)
    with _client_for(args) as client:
        progress = client.onboarding()
        if args.action != "status":
            if args.step is not None and args.step not in progress["steps"]:
                raise UsageError("Choose a step listed by 'mnerys onboarding status'")
            revision = progress["revision"] if expected is None else expected
            progress = client.update_onboarding(args.action, revision, before=progress, step=args.step)
    if args.json:
        print(json.dumps(progress, ensure_ascii=False, indent=2))
        return 0
    print("Onboarding: " + progress["status"].replace("_", " "))
    print(f"Checklist revision: {progress['revision']}")
    for step in progress["steps"]:
        mark = "x" if step in progress["reviewed"] else " "
        print(f"  [{mark}] {step}")
    print("The checklist records review only; it does not change settings or test inference.")
    return 0


# ---------------------------------------------------------------------------
# workflows — passive views, never dispatch or replay a workflow
# ---------------------------------------------------------------------------

def cmd_workflows(args: argparse.Namespace) -> int:
    if args.status is not None and args.view != "list":
        raise UsageError("Only workflow list accepts a schedule status filter")
    if (args.view in {"runs", "link"}) != (args.workflow_id is not None):
        raise UsageError("Only workflow runs and link take a workflow ID")
    pattern = r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}" if args.view == "link" else r"[A-Za-z0-9_-]{1,128}"
    if args.workflow_id is not None and not re.fullmatch(pattern, args.workflow_id):
        raise UsageError("Invalid workflow ID")
    limit = 50 if args.limit is None else args.limit
    if not 1 <= limit <= 100:
        raise UsageError("Workflow limit must be between 1 and 100")
    _require_profile(args)
    with _client_for(args) as client:
        if args.view == "link":
            url = _normalized_gateway_base(client.endpoint) + f"/workflows/{args.workflow_id}/runs"
            if args.limit is not None:
                url += f"?limit={limit}"
            result = client.workflow_view("runs", workflow_id=args.workflow_id, limit=1)
            if result.get("workflow_id") != args.workflow_id:
                raise MnerysCliError("Gateway did not confirm that workflow's Web history")
            print(json.dumps({"url": url}) if args.json else url)
            return 0
        result = client.workflow_view(args.view, workflow_id=args.workflow_id, limit=limit, status_filter=args.status)
    if args.json:
        print(json.dumps(result, ensure_ascii=True, indent=2))
        return 0
    key = "workflows" if args.view == "list" else args.view
    if schedule := result.get("schedule_state"):
        print("Schedule: " + (schedule["status"] or "unavailable"))
        if schedule["next_run"]:
            print("Next scheduled run: " + schedule["next_run"])
    def visible(value: object) -> str:
        return "".join(char for char in value if char.isprintable()) if isinstance(value, str) else ""

    for row in result[key]:
        if key == "runs":
            identifier = visible(row.get("id")) or "Unknown run"
            status = visible(row.get("status")) or "unavailable"
            started = visible(row.get("started_at")) or "not recorded"
            queued_note = ""
            if row.get("status") == "queued":
                # Older Gateways returned queue admission as started_at.
                queued = visible(row.get("queued_at", row.get("started_at"))) or "not recorded"
                queued_note = f"Queued: {queued}  "
                started = "not recorded"
            finished = visible(row.get("finished_at")) or "not recorded"
            pending = "  Stop requested; waiting for the worker." if row.get("stop_requested") is True else ""
            expired = "  Worker lease expired; final outcome not confirmed." if row.get("worker_lease_expired") is True else ""
            unconfirmed = (
                "  Worker outcome not confirmed; delivery may have occurred. Check before rerunning."
                if row.get("worker_outcome_unconfirmed") is True else ""
            )
            print(f"{identifier}  {status}  {queued_note}Started: {started}  Finished: {finished}"
                  f"{pending}{expired}{unconfirmed}")
            continue
        fields = ("id", "name", "status", "next_run" if key == "workflows" else "timestamp")
        print("  ".join(value for field in fields if (value := visible(row.get(field)))))
    if not result[key]:
        print("No saved " + key + ".")
    if result["has_more"]:
        print("Showing recent entries only. Use --limit to expand the view.")
    return 0


def cmd_reminders(args: argparse.Namespace) -> int:
    if args.action != "add" and (args.name or args.key or args.message_stdin):
        raise UsageError("Name, request key and stdin are only for 'reminders add'")
    mutations = {"cancel", "reschedule", "pause", "resume"}
    if args.action not in {"add", "reschedule", "resume"} and args.at is not None:
        raise UsageError("--at is only for adding, rescheduling or resuming")
    if (args.action in mutations) != (args.reminder_id is not None):
        raise UsageError("Changing a saved reminder requires its exact ID")
    if args.expected_revision is not None:
        if args.action not in mutations:
            raise UsageError("--expected-revision is only for changing a saved reminder")
        if not 0 <= args.expected_revision < (1 << 53):
            raise UsageError("Invalid reminder revision")
    if args.action in {"reschedule", "resume"} and (not args.at or args.expected_revision is None):
        raise UsageError(f"Use 'reminders {args.action} ID --at TIME --expected-revision REVISION'")
    if args.action == "pause" and args.expected_revision is None:
        raise UsageError("Use 'reminders pause ID --expected-revision REVISION'")
    if args.reminder_id and not re.fullmatch(r"gwr-[a-f0-9-]{30,100}", args.reminder_id):
        raise UsageError("Invalid reminder ID")
    message = None
    if args.action == "add":
        if not (args.at and args.name and args.key and args.message_stdin):
            raise UsageError("Use 'reminders add --at TIME --name TITLE --key KEY --message-stdin'")
        raw_message = sys.stdin.read(502)
        message = raw_message.strip()
        if len(raw_message) > 501 or not message or len(message) > 500:
            raise UsageError("Reminder text must contain 1–500 characters")
    _require_profile(args)
    with _client_for(args) as client:
        if args.action == "add":
            result = client.add_reminder(key=args.key, name=args.name, message=message, scheduled_at=args.at)
        elif args.action == "cancel":
            result = client.cancel_reminder(args.reminder_id, expected_revision=args.expected_revision)
        elif args.action == "pause":
            result = client.pause_reminder(args.reminder_id, expected_revision=args.expected_revision)
        elif args.action in {"reschedule", "resume"}:
            result = client.reschedule_reminder(
                args.reminder_id, scheduled_at=args.at, expected_revision=args.expected_revision,
                resume=args.action == "resume",
            )
        else:
            result = client.list_reminders()
    if args.json:
        print(json.dumps(result, ensure_ascii=True, indent=2))
    else:
        rows = result.get("reminders", [result])
        for row in rows:
            revision = f"  [revision {row['revision']}]" if "revision" in row else ""
            text = f"{row['id']}  {row['status']}  {row['scheduled_at']}  {row['name']}{revision}"
            if "receipt_recorded_at" in row:
                text += f"  [in-app receipt recorded {row['receipt_recorded_at']}]"
            print("".join(char for char in text if char.isprintable()))
        if not rows:
            print("No private Web reminders.")
        elif result.get("has_more"):
            print("Showing recent reminders only.")
    return 0


# ---------------------------------------------------------------------------
# limits — truthful provider/catalog field values for an admitted session
# ---------------------------------------------------------------------------

def cmd_limits(args: argparse.Namespace) -> int:
    _require_profile(args)
    with _client_for(args) as client:
        result = client.model_limits(args.session)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        def show(field, source):
            value = result.get(field)
            return (
                f"{int(value):,} tokens ({result.get(source, 'unknown')})"
                if isinstance(value, int) and not isinstance(value, bool) and value > 0
                else "Unknown (not unlimited)"
            )
        print(_terminal_text("Model: " + str(result.get("model") or "Unknown")))
        if isinstance(result.get("endpoint_id"), str) and result["endpoint_id"]:
            print(_terminal_text("Route: " + result["endpoint_id"]))
        print("Context: " + show("context_length", "context_source"))
        print("Max output: " + show("max_output_tokens", "max_output_source"))
        applied = result.get("max_tokens_override")
        print("Output override: " + (
            str(applied) if applied is not None else "Provider default"
        ))
    return 0


# ---------------------------------------------------------------------------
# chat
# ---------------------------------------------------------------------------

def _read_selected_attachment(path: Path, limit: int, kind: str) -> bytes:
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise OSError
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        flags |= getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise OSError
            return handle.read(limit + 1)
    except (OSError, ValueError):
        raise UsageError(f"Could not read a selected regular {kind} file") from None


def _read_text_attachments(paths, mode: str) -> list[tuple[str, bytes]]:
    """Read only the explicitly selected files, without logging names or bytes."""
    if not paths:
        return []
    if mode != "chat" or len(paths) > 4:
        raise UsageError("Attach at most four text files in read-only chat mode")
    files = []
    for value in paths:
        path = Path(value)
        suffix = path.suffix.lower()
        if suffix not in {".txt", ".md"}:
            raise UsageError("Attachments must be UTF-8 .txt or .md files")
        body = _read_selected_attachment(path, 32768, "text")
        if len(body) > 32768:
            raise UsageError("Each attachment must be at most 32 KiB")
        try:
            decoded = body.decode("utf-8")
        except UnicodeDecodeError:
            raise UsageError("Attachments must contain valid UTF-8") from None
        if not decoded.strip() or "\x00" in decoded:
            raise UsageError("Each attachment must be nonblank UTF-8 text up to 32 KiB")
        files.append((suffix[1:], body))
    if len({body for _, body in files}) != len(files):
        raise UsageError("Attach each document once")
    return files


def cmd_chat(args: argparse.Namespace) -> int:
    if not args.message:
        raise UsageError("chat requires a message (quote it)")
    paths, image_path = getattr(args, "attach", []), getattr(args, "image", None)
    image = None
    if image_path is not None:
        if args.mode != "chat" or paths or not args.session:
            raise UsageError("Use --image with one saved conversation (--session) in read-only chat")
        path = Path(image_path)
        suffix = path.suffix.lower()
        if suffix not in {".png", ".jpg", ".jpeg"}:
            raise UsageError("The image must be PNG or JPEG")
        image_bytes = _read_selected_attachment(path, 2 * 1024 * 1024, "image")
        if not 0 < len(image_bytes) <= 2 * 1024 * 1024:
            raise UsageError("The image must be nonempty and at most 2 MiB")
        image = ("png" if suffix == ".png" else "jpg", image_bytes)
    files = _read_text_attachments(paths, args.mode)
    profiles = load_profiles()
    endpoint, token = resolve_endpoint(profiles, args.profile)
    client = GatewayClient(endpoint, token)

    def _cancel(_signum, _frame):  # POSIX signal path
        raise KeyboardInterrupt

    if hasattr(_cancel, "__name__") and sys.platform != "win32":
        try:
            import signal
            signal.signal(signal.SIGINT, _cancel)
        except (ValueError, OSError):
            pass

    turn_id: str | None = None
    session_id: str | None = None
    try:
        session_id = args.session or _pick_or_create_session(client)
        image_id = None
        if image is not None:
            client.require_image_input(session_id)
            image_id = client.upload_image_attachment(*image)
        elif files:
            client.session_settings(session_id)
        attachment_ids = tuple(client.upload_text_attachment(suffix, body) for suffix, body in files)
        created = client.create_turn(
            session_id, args.message, mode=args.mode,
            idempotency_key=args.idempotency_key,
            **({"attachment_ids": attachment_ids} if attachment_ids else {}),
            **({"image_attachment_id": image_id} if image_id is not None else {}),
        )
        turn_id = created["turn_id"]
        print(_terminal_text(f"Turn: {turn_id}"), file=sys.stderr)
        _stream_turn(client, turn_id, session_id, args)
        return 0
    except KeyboardInterrupt:
        if turn_id and session_id:
            try:
                client.cancel_turn(turn_id, session_id)
                print("\n[cancelled]", file=sys.stderr)
            except MnerysCliError:
                print("\n[cancel request failed]", file=sys.stderr)
        raise Cancelled("interrupted") from None
    finally:
        client.close()


def _require_profile(args: argparse.Namespace) -> None:
    load_profiles()


def _client_for(args: argparse.Namespace) -> GatewayClient:
    profiles = load_profiles()
    endpoint, token = resolve_endpoint(profiles, args.profile)
    return GatewayClient(endpoint, token)


def _pick_or_create_session(client: GatewayClient) -> str:
    """Never choose between multiple saved conversations on the caller's behalf."""
    configured = os.environ.get("MNERYS_SESSION_ID")
    if configured:
        return configured
    sessions = client.sessions()
    if len(sessions) > 1:
        raise UsageError("Multiple conversations. Use --session ID from 'mnerys sessions list' "
                         "or create a conversation with 'mnerys sessions new'.")
    if sessions:
        return sessions[0]["id"]
    name = os.environ.get("MNERYS_TEST_SESSION") or f"cli-{os.getpid()}"
    return client.create_session(name=name)["id"]


def _stream_turn(
    client: GatewayClient, turn_id: str, session_id: str,
    args: argparse.Namespace,
) -> None:
    after = 0
    rendered_any = False
    final_text: str | None = None
    page_limit = 100
    for _round in range(1200):
        if args.json:
            # Validate the ordered event page before any structured output.
            items = client.replay_turn_page(turn_id, after=after, limit=page_limit)["events"]
        else:
            items = client.turn_events(turn_id, after_seq=after)
        for item in items:
            sequence = int(item.get("sequence", 0))
            kind = item.get("kind", "")
            payload = item.get("payload") or {}
            if kind == "message.delta":
                text = payload.get("text", "")
                if text and not args.json:
                    print(text, end="", flush=True)
                    rendered_any = True
            elif kind == "message.final":
                text = payload.get("text")
                if args.json:
                    if not isinstance(text, str):
                        raise MnerysCliError("Gateway did not confirm the final reply")
                    final_text = text
                elif text and not rendered_any:
                    print(text, end="", flush=True)
            elif kind == "turn.completed":
                if args.json:
                    if final_text is None:
                        raise MnerysCliError("Gateway did not confirm the final reply")
                    print(json.dumps({
                        "turn_id": turn_id, "status": "completed", "text": final_text,
                    }, ensure_ascii=False, indent=2))
                elif rendered_any:
                    print()
                return
            elif kind == "turn.awaiting_approval":
                print(
                    "\n[approval required: this turn waits for an owner-approved "
                    "decision in the Web or another authorized path]",
                    file=sys.stderr,
                )
                after = sequence
            elif args.json and kind == "turn.cancelled":
                raise Cancelled("turn cancelled on the Gateway")
            elif kind == "turn.failed":
                print(
                    f"\n[turn failed: {payload.get('code') or 'unknown'}]",
                    file=sys.stderr,
                )
                raise MnerysCliError("turn failed on the Gateway")
            after = max(after, sequence)
        # A full page may have more confirmed events ready. Otherwise poll
        # for newly recorded events with a bounded sleep.
        if not args.json or len(items) < page_limit:
            time.sleep(0.4)
    raise MnerysCliError("stream timed out waiting for a terminal event")


# ---------------------------------------------------------------------------
# serve (local runtime only)
# ---------------------------------------------------------------------------

def cmd_serve(args: argparse.Namespace) -> int:
    """Run the configured local Mnerys server (installed local runtime only)."""
    configured_dir = os.environ.get("MNERYS_APP_DIR")
    if not configured_dir:
        raise ConfigError(
            "serve requires the local Mnerys runtime. Set MNERYS_APP_DIR to the "
            "installed application directory (remote-only installs do not "
            "include the server).",
        )
    try:
        app_dir = Path(configured_dir).expanduser().resolve(strict=True)
        valid_app = app_dir.is_dir() and (app_dir / "app.py").is_file()
    except (OSError, RuntimeError, ValueError):
        valid_app = False
    if not valid_app:
        raise ConfigError("MNERYS_APP_DIR must point to the local Mnerys runtime directory containing app.py.")
    if not 0 <= args.port <= 65535:
        raise UsageError("Use a port from 0 to 65535 (0 lets the operating system select one).")

    python = os.environ.get("MNERYS_APP_PYTHON") or sys.executable
    command = [
        python, "-m", "uvicorn", "app:app",
        "--host", args.host, "--port", str(args.port),
    ]
    if args.debug:
        command.append("--reload")
    print(f"Launching Mnerys local server on {args.host}:{args.port}")
    print(f"App dir: {app_dir}", flush=True)
    try:
        if os.name == "posix":
            # Keep the supervisor's PID on Uvicorn. An intermediate child
            # would keep listening when only the CLI receives SIGTERM.
            previous_dir = Path.cwd()
            try:
                os.chdir(app_dir)
                os.execvp(python, command)
            finally:
                # Reached only if the executable could not be replaced.
                os.chdir(previous_dir)
        result = subprocess.run(command, cwd=app_dir, check=False)
    except KeyboardInterrupt:
        print("\n[server stopped]", file=sys.stderr)
        return 0
    except (OSError, ValueError):
        raise ConfigError(
            "Could not launch the configured runtime. Check MNERYS_APP_PYTHON "
            "and that MNERYS_APP_DIR is still accessible."
        ) from None
    return result.returncode


# ---------------------------------------------------------------------------
# dispatch helpers
# ---------------------------------------------------------------------------

def add_common_parser(subparsers, name: str, help_text: str) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(name, help=help_text)
    parser.add_argument("--profile", default=None, help="named profile to use")
    return parser
