"""Private, read-only Web access to the same workflow history as the CLI."""

from html import escape
import logging
import re

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.exc import SQLAlchemyError

from core.middleware import with_asgi_root_path
from routes.saved_view_helpers import saved_view_browser_owner, saved_view_headers

router = APIRouter(tags=["workflow history"])
logger = logging.getLogger(__name__)
_WORKFLOW_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


def private_workflow_history_url(request: Request, owner: str | None, workflow_id: str) -> str | None:
    """Advertise the browser-only view only to the matching signed-in owner."""
    if not owner or not _WORKFLOW_ID.fullmatch(workflow_id):
        return None
    if getattr(request.app.state, "gateway_workflow_views", None) is None:
        return None
    try:
        browser_owner = saved_view_browser_owner(request, resource="workflow")
    except HTTPException:
        return None
    if browser_owner != owner:
        return None
    return with_asgi_root_path(request.scope, f"/workflows/{workflow_id}/runs")


def _time(value: str | None) -> str:
    if not value:
        return "not recorded"
    text = escape(value)
    return f'<time datetime="{text}">{text}</time>'


@router.get("/workflows/{workflow_id}/runs", response_class=HTMLResponse)
def workflow_run_history(
    request: Request, workflow_id: str, limit: int = Query(50, ge=1, le=100),
) -> HTMLResponse:
    owner = saved_view_browser_owner(request, resource="workflow")
    if not _WORKFLOW_ID.fullmatch(workflow_id):
        raise HTTPException(404, "Workflow not found")
    history = getattr(request.app.state, "gateway_workflow_views", None)
    if history is None:
        raise HTTPException(503, "Workflow history unavailable")
    try:
        view = history.runs(owner, workflow_id, limit=limit)
    except SQLAlchemyError as exc:
        logger.warning("Workflow history unavailable (%s)", type(exc).__name__)
        raise HTTPException(503, "Workflow history unavailable") from None
    if view is None:
        raise HTTPException(404, "Workflow not found")

    rows = [
        '<li class="turn-id"><strong>' + escape(row["status"] or "unavailable")
        + '</strong> · <code>' + escape(row["id"]) + '</code><br>'
        + (('Queued ' + _time(row["queued_at"]) + ' · ') if "queued_at" in row else '')
        + 'Started ' + _time(row["started_at"]) + ' · Finished ' + _time(row["finished_at"])
        + ('<br>Worker lease expired; final outcome not confirmed.' if row.get("worker_lease_expired") is True else '')
        + (
            '<br>Worker outcome not confirmed; delivery may have occurred. Check before rerunning.'
            if row["status"] == "aborted" and row.get("worker_outcome_unconfirmed") is True else ''
        )
        + ('<br>Stop requested; waiting for the worker.' if row.get("stop_requested") is True else '')
        + '</li>'
        for row in view["runs"]
    ]
    schedule = view["schedule_state"]
    schedule_status = escape(schedule["status"] or "unavailable")
    next_run = schedule["next_run"]
    next_run_text = (
        f'<p class="turn-id">Next scheduled run: {_time(next_run)}</p>' if next_run else ""
    )
    results = "<ol>" + "".join(rows) + "</ol>" if rows else "<p>No saved runs.</p>"
    truncated = f"<p>Showing only the latest {limit} saved runs.</p>" if view["has_more"] else ""
    tasks = escape(with_asgi_root_path(request.scope, "/tasks"), quote=True)
    stylesheet = escape(with_asgi_root_path(request.scope, "/static/css/turn-view.css"), quote=True)
    return HTMLResponse(
        f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex,nofollow"><title>Workflow history · Mnerys</title>
<link rel="stylesheet" href="{stylesheet}"></head><body><main>
<a href="{tasks}">Back to tasks</a>
<h1>Workflow history</h1>
<p>Read only. Viewing saved run status does not start, resume, or cancel work.</p>
<p class="turn-id">Workflow ID: <code>{workflow_id}</code></p>
<p class="turn-id">From CLI: <code>mnerys workflows runs {workflow_id} --limit {limit}</code></p>
<p class="turn-id">Schedule: {schedule_status}</p>
{next_run_text}{results}{truncated}</main></body></html>""",
        headers=saved_view_headers(),
    )
