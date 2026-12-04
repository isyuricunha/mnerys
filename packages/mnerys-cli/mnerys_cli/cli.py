"""Mnerys command line adapter.

Entry point: ``mnerys``. Kept deliberately independent of the Mnerys web
server, database and agent loop: it is a lightweight client of the shared
authenticated Gateway API v1.
"""

import argparse
import os
import sys

from mnerys_cli.config import active_profile_name, load_profiles, resolve_endpoint
from mnerys_cli.errors import MnerysCliError
from mnerys_cli.version import distribution_version

DESCRIPTION = "Mnerys: authenticated turns against the shared Gateway."


class _VersionAction(argparse.Action):
    """Print the installed distribution version when the flag is used.

    Resolution happens only on ``--version`` so a broken or missing
    installation still allows ``--help`` and every other command, while the
    version flag itself fails loudly (exit 6) instead of reporting a wrong
    release.
    """

    def __call__(self, parser, namespace, values, option_string=None):
        try:
            version = distribution_version()
        except MnerysCliError as exc:
            print(f"mnerys: {exc}", file=sys.stderr)
            raise SystemExit(exc.exit_code) from None
        print(f"mnerys {version}")
        raise SystemExit(0)


def _common_parser(subparsers, name: str, help_text: str) -> argparse.ArgumentParser:
    """A parser with the shared --profile selector, without importing the
    network client (so trivial help/version invocations stay dependency-free)."""
    parser = subparsers.add_parser(name, help=help_text)
    parser.add_argument("--profile", default=None, help="named profile to use")
    return parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mnerys",
        description=DESCRIPTION,
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--version", action=_VersionAction, nargs=0,
        help="print the installed mnerys-cli version and exit",
    )
    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND")

    tui = subparsers.add_parser(
        "tui", help="launch the interactive Mnerys terminal interface",
    )
    tui.add_argument("--profile", default=None, help="named profile to use")

    connect = subparsers.add_parser(
        "connect", help="configure and select an authenticated Gateway profile",
    )
    connect.add_argument("--profile", default="default", help="profile name")
    connect.add_argument("--endpoint", default=None, help="Gateway base URL")
    credential_source = connect.add_mutually_exclusive_group()
    credential_source.add_argument("--token", default=None, help=argparse.SUPPRESS)
    credential_source.add_argument(
        "--token-stdin", action="store_true",
        help="read the API token from stdin instead of MNERYS_TOKEN (empty means no token)",
    )

    connect.add_argument(
        "--verify", action="store_true",
        help="check authenticated Gateway access before replacing the saved profile",
    )

    chat = subparsers.add_parser(
        "chat", help="run a non-interactive chat/agent turn",
    )
    chat.add_argument("message", nargs="?", default=None)
    chat.add_argument("--profile", default=None)
    chat.add_argument("--session", default=None, help="target session id")
    chat.add_argument(
        "--mode", choices=("chat", "agent"), default="chat",
        help="turn composition mode",
    )
    chat.add_argument("--idempotency-key", default=None)
    chat.add_argument("--attach", action="append", default=[], metavar="PATH",
                      help="attach up to four UTF-8 .txt/.md files (32 KiB per file, chat only)")
    chat.add_argument("--image", metavar="PATH", help="one PNG or JPEG (2 MiB) in a saved vision chat")
    chat.add_argument("--json", action="store_true", help="structured output")

    sessions = _common_parser(subparsers, "sessions", "create, search, view or edit saved conversations")
    sessions.add_argument("view", nargs="?", default="list", choices=("list", "new", "show", "settings", "edit", "export", "link", "search", "archived", "archive", "restore"))
    sessions.add_argument("session_id", nargs="?", help="search phrase for search, or exact conversation ID for show, settings, edit, export, link, archive or restore")
    sessions.add_argument("--name", help="conversation name for new or edit")
    sessions.add_argument("--model", help="registered model ID")
    sessions.add_argument("--endpoint-id", help="registered provider endpoint ID")
    directory = sessions.add_mutually_exclusive_group()
    directory.add_argument("--cwd", help="working directory on the Gateway host")
    directory.add_argument("--clear-cwd", action="store_true")
    reasoning_edit = sessions.add_mutually_exclusive_group()
    reasoning_edit.add_argument("--reasoning", help="session reasoning setting")
    reasoning_edit.add_argument("--clear-reasoning", action="store_true")
    sessions.add_argument("--expected-revision", type=int, help="only edit the last reviewed revision")
    sessions.add_argument("--limit", type=int, help="history page size (1–500) or search limit (1–50)")
    sessions.add_argument("--offset", type=int, help="history page offset")
    sessions.add_argument("--archived", action="store_true", help="search archived conversations only")
    sessions.add_argument("--json", action="store_true", help="structured output")

    turns = _common_parser(subparsers, "turns", "list, check, watch, replay, link or cancel saved turns")
    turns.add_argument("action", choices=("list", "status", "watch", "replay", "link", "cancel"))
    turns.add_argument("turn_id", nargs="?", help="existing Gateway turn ID (not used by list)")
    turns.add_argument("--session", help="exact conversation ID for list or cancel")
    turns.add_argument("--wait", type=int, help="maximum watch duration in seconds, 1–300")
    turns.add_argument("--live", action="store_true", help="preview new assistant text while watching")
    turns.add_argument("--after", type=int, help="read events after this sequence")
    turns.add_argument("--limit", type=int, help="maximum number of results (list: 1–100, replay: 1–500)")
    turns.add_argument("--json", action="store_true", help="structured output")

    agents = _common_parser(
        subparsers, "agents", "list advertised Gateway agents",
    )
    agents.add_argument("action", nargs="?", choices=("list",),
                        help=argparse.SUPPRESS)
    agents.add_argument("--json", action="store_true")

    models = _common_parser(
        subparsers, "models", "list models or read recent private provider observations",
    )
    models.add_argument("action", nargs="?", default="list", choices=("list", "health"),
                        help="health reads recent private observations without probing")
    models.add_argument("--endpoint-id", help="only show models at the exact registered endpoint")
    models.add_argument(
        "--image-capable", action="store_true",
        help="only show routes with cached image-to-text support (no provider probe)",
    )
    models.add_argument("--json", action="store_true")

    reasoning = _common_parser(
        subparsers, "reasoning",
        "show or set global reasoning effort for Chat, Utility and Research",
    )
    reasoning.add_argument(
        "level", nargs="?", choices=("auto", "off", "low", "medium", "high", "max"),
        help="omit to inspect; supply a level to save it for this account",
    )
    reasoning.add_argument("--json", action="store_true")

    approvals = _common_parser(subparsers, "approvals", "inspect saved approval status without deciding")
    approvals.add_argument("view", nargs="?", default="list", choices=("list", "show"))
    approvals.add_argument("approval_id", nargs="?", help="approval ID for the show view")
    approvals.add_argument("--session", required=True, help="authorized conversation ID")
    approvals.add_argument("--json", action="store_true", help="structured output")

    onboarding = _common_parser(
        subparsers, "onboarding", "view or update the shared account setup checklist",
    )
    onboarding.add_argument(
        "action", nargs="?", default="status",
        choices=("status", "resume", "review", "skip", "restart", "finish"),
    )
    onboarding.add_argument("step", nargs="?", help="checklist step for the review action")
    onboarding.add_argument("--expected-revision", type=int, help="only change the reviewed checklist revision")
    onboarding.add_argument("--json", action="store_true", help="structured output")

    workflows = _common_parser(subparsers, "workflows", "inspect saved workflow status and receipts")
    workflows.add_argument("view", nargs="?", default="list", choices=("list", "runs", "notifications", "link"))
    workflows.add_argument("workflow_id", nargs="?", help="workflow ID for runs or link")
    workflows.add_argument("--limit", type=int, help="number of recent entries, 1–100 (default 50)")
    workflows.add_argument("--status", choices=("active", "paused"), help="filter the list by saved schedule status")
    workflows.add_argument("--json", action="store_true", help="structured output")

    reminders = _common_parser(subparsers, "reminders", "schedule private one-time Web reminders")
    reminders.add_argument("action", nargs="?", default="list", choices=("list", "add", "reschedule", "pause", "resume", "cancel"))
    reminders.add_argument("reminder_id", nargs="?", help="reminder ID for changing or cancelling a saved reminder")
    reminders.add_argument("--at", help="explicit-offset ISO instant, including seconds")
    reminders.add_argument("--expected-revision", type=int, help="reviewed revision from reminders list")
    reminders.add_argument("--name", help="short reminder title")
    reminders.add_argument("--key", help="stable request key; reuse it if a response was lost")
    reminders.add_argument("--message-stdin", action="store_true", help="read reminder text from stdin")
    reminders.add_argument("--json", action="store_true", help="structured output")

    limits = _common_parser(
        subparsers, "limits", "inspect the selected session's model context and output limits",
    )
    limits.add_argument("--session", required=True, help="authorized session id")
    limits.add_argument("--json", action="store_true")

    tools = _common_parser(
        subparsers, "tools", "list discoverable tools",
    )
    tools.add_argument("action", nargs="?", choices=("list",),
                       help=argparse.SUPPRESS)
    tools.add_argument("--json", action="store_true")

    _doctor = _common_parser(
        subparsers, "doctor", "diagnose installation, configuration, Gateway",
    )
    _doctor.add_argument("--server-build", action="store_true", help="show the connected Gateway's reported build")

    serve = _common_parser(
        subparsers, "serve", "run a configured local server (local runtime required)",
    )
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=7021)
    serve.add_argument("--debug", action="store_true")

    return parser


def _interactive_terminal() -> bool:
    """True when both stdin and stdout are attached to a TTY."""
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def _launch_tui(args: argparse.Namespace) -> int:
    """Resolve the profile and hand the loop to the Textual application."""
    profile = getattr(args, "profile", None)
    try:
        profiles = load_profiles()
        endpoint, token = resolve_endpoint(profiles, profile)
    except MnerysCliError as exc:
        print(f"mnerys: {exc}", file=sys.stderr)
        return exc.exit_code
    from mnerys_cli.tui import run_tui

    try:
        selected_profile = None if os.environ.get("MNERYS_ENDPOINT") else active_profile_name(profiles, profile)
        return run_tui(endpoint, token, profile=selected_profile)
    except MnerysCliError as exc:
        print(f"mnerys: {exc}", file=sys.stderr)
        return exc.exit_code


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        if _interactive_terminal():
            # An interactive terminal attached to a real profile launches the
            # TUI; everything else keeps the classic help behavior.
            return _launch_tui(args)
        parser.print_help()
        return 0
    if args.command == "tui":
        return _launch_tui(args)
    # Commands import the network client lazily so --version/--help work
    # even when optional runtime dependencies are missing or installing.
    from mnerys_cli import commands

    def run() -> int:
        if args.command == "connect":
            return commands.cmd_connect(args)
        if args.command == "chat":
            return commands.cmd_chat(args)
        if args.command == "sessions":
            return commands.cmd_sessions(args)
        if args.command == "turns":
            return commands.cmd_turns(args)
        if args.command == "agents":
            return commands._discover(args, "agents")
        if args.command == "models":
            return commands.cmd_model_health(args) if args.action == "health" else commands._discover(args, "models")
        if args.command == "reasoning":
            return commands.cmd_reasoning(args)
        if args.command == "approvals":
            return commands.cmd_approvals(args)
        if args.command == "onboarding":
            return commands.cmd_onboarding(args)
        if args.command == "workflows":
            return commands.cmd_workflows(args)
        if args.command == "reminders":
            return commands.cmd_reminders(args)
        if args.command == "limits":
            return commands.cmd_limits(args)
        if args.command == "tools":
            return commands._discover(args, "tools")
        if args.command == "doctor":
            return commands.cmd_doctor(args)
        if args.command == "serve":
            return commands.cmd_serve(args)
        parser.print_help()
        return 2

    try:
        return int(run() or 0)
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 5
    except MnerysCliError as exc:
        print(f"mnerys: {exc}", file=sys.stderr)
        return exc.exit_code
    except BrokenPipeError:
        return 1


if __name__ == "__main__":
    sys.exit(main())