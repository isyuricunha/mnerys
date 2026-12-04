"""Owner-confirmed Web link for the currently selected TUI conversation."""

import re
import shlex
import sys

from mnerys_cli.commands import _normalized_gateway_base
from mnerys_cli.errors import MnerysCliError, UsageError


async def confirmed_conversation_url(client, session_id: str) -> str:
    # Match the exact identity and authenticated settings request used by
    # `mnerys sessions link`. Do not trust remote URLs or include credentials.
    if not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", session_id):
        raise UsageError("Invalid conversation ID for a Web link")
    base = _normalized_gateway_base(client.endpoint)
    confirmed = await client.session_settings(session_id)
    if not isinstance(confirmed, dict) or confirmed.get("id") != session_id:
        raise MnerysCliError("Gateway did not confirm the saved conversation")
    return f"{base}/#conversation={session_id}"


def conversation_export_command(session_id: str, profile: str | None) -> str | None:
    """Render a command for the confirmed ID, without credentials or redirection."""
    command = f"mnerys sessions export {session_id}"
    if not profile:
        return command
    if not profile.isprintable():
        # An exotic stored name can include terminal control characters. Do
        # not display it or silently suggest exporting with another profile.
        return None
    if sys.platform == "win32":
        # Windows examples in the modal target PowerShell.
        quoted = "'" + re.sub(r"['‘’]", lambda match: match[0] * 2, profile) + "'"
    else:
        quoted = shlex.quote(profile)
    separator = "=" if profile.startswith("-") else " "
    return f"{command} --profile{separator}{quoted}"
