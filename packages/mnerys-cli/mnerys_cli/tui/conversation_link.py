"""Owner-confirmed Web link for the currently selected TUI conversation."""

import re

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
