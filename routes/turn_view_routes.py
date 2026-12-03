"""Read-only, authenticated Web view of one persisted Gateway turn."""

from html import escape
import re

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from core.middleware import with_asgi_root_path
from routes.auth_routes import SESSION_COOKIE
from src.auth_helpers import is_delegated_credential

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


@router.get("/turns/{turn_id}", response_class=HTMLResponse)
def turn_view(request: Request, turn_id: str) -> HTMLResponse:
    """Read the exact saved result; never start, resume, or approve work."""
    auth = getattr(request.app.state, "auth_manager", None)
    lookup = getattr(auth, "get_username_for_token", None)
    owner = None
    if callable(lookup) and not is_delegated_credential(request):
        owner = lookup(request.cookies.get(SESSION_COOKIE))
    if not owner:
        raise HTTPException(401, "Sign in to view this turn")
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
{result}
<section id="saved-turn-preview" aria-labelledby="preview" hidden>
<h2 id="preview">Live preview (incomplete)</h2><pre dir="auto"></pre></section>
<p id="saved-turn-empty"{" hidden" if text else ""}>No completed response is available for this turn.</p>
<button id="saved-turn-watch" type="button" hidden>Watch status</button>
<p id="saved-turn-watch-detail" class="hint" role="status"></p>
<p class="hint">Reload to check the saved status. Viewing this page does not run the model.</p>
</main>{f'<script src="{script}" defer></script>' if can_watch else ''}</body></html>""",
        headers={
            "Cache-Control": "private, no-store",
            "Referrer-Policy": "no-referrer",
            "X-Robots-Tag": "noindex, nofollow",
        },
    )
