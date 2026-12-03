"""Read-only, authenticated Web view of one persisted Gateway turn."""

from html import escape
import re

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from core.middleware import with_asgi_root_path
from routes.auth_routes import SESSION_COOKIE
from src.auth_helpers import is_delegated_credential
from src.gateway_turn_records import TurnRecordError

router = APIRouter(tags=["turn view"])
_TURN_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_STATUS = {
    "running": "Still running",
    "completed": "Completed",
    "cancelled": "Cancelled",
    "failed": "Failed",
    "interrupted": "Interrupted",
    "awaiting_approval": "Awaiting review",
    "approval_decided": "Review recorded",
}


def read_saved_turn(
    request: Request, turn_id: str, owner: str, after_text: int | None = None,
) -> dict:
    if not _TURN_ID.fullmatch(turn_id):
        raise HTTPException(404, "Turn not found")
    records = getattr(request.app.state, "gateway_turn_records", None)
    if records is None:
        raise HTTPException(503, "Saved turns are unavailable")

    view = records.read_current_session_turn_view(turn_id=turn_id, owner=owner, after_text=after_text)
    if view is None:
        raise HTTPException(404, "Turn not found")

    result = {"turn_id": turn_id, "status": view["status"], "text": view["text"]}
    if after_text is not None:
        result.update(preview=view["preview"], next_after_text=view["next_after_text"])
    return result


def _browser_owner(request: Request) -> str:
    auth = getattr(request.app.state, "auth_manager", None)
    lookup = getattr(auth, "get_username_for_token", None)
    owner = None
    if callable(lookup) and not is_delegated_credential(request):
        owner = lookup(request.cookies.get(SESSION_COOKIE))
    if not owner:
        raise HTTPException(401, "Sign in to view this turn")
    return owner


def _private_headers() -> dict[str, str]:
    return {
        "Cache-Control": "private, no-store",
        "Referrer-Policy": "no-referrer",
        "X-Robots-Tag": "noindex, nofollow",
    }


@router.get("/turns/{turn_id}", response_class=HTMLResponse)
def turn_view(request: Request, turn_id: str) -> HTMLResponse:
    """Read the exact saved result; never start, resume, or approve work."""
    owner = _browser_owner(request)
    view = read_saved_turn(request, turn_id, owner)
    status = _STATUS.get(view["status"], "Unavailable")
    text = view["text"]
    result = (
        f'<section id="saved-turn-answer" aria-labelledby="answer"{" hidden" if not text else ""}>'
        f'<h2 id="answer">Saved response</h2><pre dir="auto">{escape(text or "")}</pre></section>'
    )
    home = escape(with_asgi_root_path(request.scope, "/"), quote=True)
    css = escape(with_asgi_root_path(request.scope, "/static/css/turn-view.css"), quote=True)
    script = escape(with_asgi_root_path(request.scope, "/static/js/turnView.js"), quote=True)
    watch_url = escape(with_asgi_root_path(request.scope, f"/api/v1/turns/{turn_id}/saved-view"), quote=True)
    recent = escape(with_asgi_root_path(request.scope, f"/turns/{turn_id}/conversation"), quote=True)
    approvals = escape(with_asgi_root_path(request.scope, f"/turns/{turn_id}/approvals"), quote=True)
    can_watch = view["status"] == "running"
    return HTMLResponse(
        f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>Saved turn · Mnerys</title>
<link rel="stylesheet" href="{css}">
</head><body><main data-turn-id="{turn_id}" data-status-url="{watch_url}">
<a href="{home}">Back to Mnerys</a>
<h1>Saved turn</h1>
<p><strong id="saved-turn-status" aria-live="polite">{status}</strong> · <span>Read only</span></p>
<p class="turn-id"><span>Turn ID:</span> <code>{turn_id}</code></p>
<p class="turn-id"><span>Follow from CLI:</span> <code>mnerys turns watch {turn_id} --live</code></p>
<p><a href="{recent}">Recent turns in this conversation</a> · <a href="{approvals}">Approval history</a></p>
{result}
<section id="saved-turn-preview" aria-labelledby="preview" hidden>
<h2 id="preview">Live preview (incomplete)</h2><pre dir="auto"></pre></section>
<p id="saved-turn-empty"{" hidden" if text else ""}>No completed response is available for this turn.</p>
<button id="saved-turn-watch" type="button" hidden>Watch status</button>
<p id="saved-turn-watch-detail" class="hint" role="status"></p>
<p class="hint">Reload to check the saved status. Viewing this page does not run the model.</p>
</main>{f'<script src="{script}" defer></script>' if can_watch else ''}</body></html>""",
        headers=_private_headers(),
    )


_APPROVAL_STATUS = {
    "pending": "Recorded as pending",
    "consumed": "Approval used",
    "denied": "Denied",
    "expired": "Expired",
    "superseded": "Superseded",
}


@router.get("/turns/{turn_id}/approvals", response_class=HTMLResponse)
def turn_approval_history(request: Request, turn_id: str) -> HTMLResponse:
    """Browser counterpart of the CLI's read-only approval list."""
    owner = _browser_owner(request)
    if not _TURN_ID.fullmatch(turn_id):
        raise HTTPException(404, "Turn not found")
    records = getattr(request.app.state, "gateway_turn_records", None)
    if records is None:
        raise HTTPException(503, "Approval history is unavailable")
    reference = records.read_owned_turn_session_reference(turn_id=turn_id, owner=owner)
    if reference is None or not reference[1]:
        raise HTTPException(404, "Turn not found")
    session_id, incarnation = reference
    try:
        rows = records.list_current_session_approvals(
            owner=owner, session_id=session_id, incarnation_id=incarnation,
        )
    except TurnRecordError:
        raise HTTPException(404, "Conversation not found") from None
    if rows is None:
        raise HTTPException(404, "Conversation not found")

    items = [
        '<li class="turn-id"><strong>' + escape(row["tool_name"]) + '</strong> · '
        + escape(_APPROVAL_STATUS.get(row["status"], "Unavailable"))
        + '<br><code>' + escape(row["approval_id"]) + '</code></li>'
        for row in rows
    ]
    results = "<ol>" + "".join(items) + "</ol>" if items else "<p>No saved approvals.</p>"
    back = escape(with_asgi_root_path(request.scope, f"/turns/{turn_id}"), quote=True)
    css = escape(with_asgi_root_path(request.scope, "/static/css/turn-view.css"), quote=True)
    return HTMLResponse(
        f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>Approval history · Mnerys</title>
<link rel="stylesheet" href="{css}">
</head><body><main aria-labelledby="title">
<a href="{back}">Back to saved turn</a>
<h1 id="title">Approval history</h1>
<p>Read only. Recorded status does not authorize an action.</p>
<p class="turn-id">From CLI: <code>mnerys approvals list --session {escape(session_id)}</code></p>
<p class="hint">Up to 50 recent approvals in this conversation.</p>
{results}
</main></body></html>""",
        headers=_private_headers(),
    )


@router.get("/turns/{turn_id}/conversation", response_class=HTMLResponse)
def turn_conversation(request: Request, turn_id: str) -> HTMLResponse:
    """Show only recent exact IDs and statuses, never conversation text."""
    owner = _browser_owner(request)
    if not _TURN_ID.fullmatch(turn_id):
        raise HTTPException(404, "Turn not found")
    records = getattr(request.app.state, "gateway_turn_records", None)
    if records is None:
        raise HTTPException(503, "Saved turns are unavailable")
    reference = records.read_owned_turn_session_reference(turn_id=turn_id, owner=owner)
    if reference is None:
        raise HTTPException(404, "Turn not found")
    session_id, incarnation = reference
    if not isinstance(incarnation, str) or not incarnation:
        raise HTTPException(404, "Conversation not found")
    turns = records.list_current_session_turns(
        session_id=session_id, owner=owner, incarnation_id=incarnation, limit=25,
    )
    if turns is None:
        raise HTTPException(404, "Conversation not found")

    cli = (
        f'<p class="turn-id"><code>mnerys turns list --session {escape(session_id)}</code></p>'
        if _TURN_ID.fullmatch(session_id) else ''
    )
    rows = []
    for item in turns:
        ident = item["turn_id"]
        if not _TURN_ID.fullmatch(ident):
            continue
        url = escape(with_asgi_root_path(request.scope, f"/turns/{ident}"), quote=True)
        rows.append(
            f'<li class="turn-id"><a href="{url}"><code>{escape(ident)}</code></a>'
            f' · {escape(_STATUS.get(item["status"], "Unavailable"))}</li>'
        )
    result = "<ol>" + "".join(rows) + "</ol>" if rows else "<p>No saved turns available.</p>"
    back = escape(with_asgi_root_path(request.scope, f"/turns/{turn_id}"), quote=True)
    css = escape(with_asgi_root_path(request.scope, "/static/css/turn-view.css"), quote=True)
    return HTMLResponse(
        f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex,nofollow"><title>Recent turns · Mnerys</title>
<link rel="stylesheet" href="{css}"></head><body><main>
<a href="{back}">Back to saved turn</a>
<h1>Recent turns</h1>
<p>Saved status only. Viewing this list does not run a model.</p>
{cli}{result}</main></body></html>""",
        headers=_private_headers(),
    )
