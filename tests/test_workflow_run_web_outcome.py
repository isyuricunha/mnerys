"""The private workflow history only renders the allow-listed recovery warning."""

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes.auth_routes import SESSION_COOKIE
from routes.workflow_view_routes import router


def test_workflow_history_distinguishes_unconfirmed_outcome_from_other_aborts():
    warning = "Worker outcome not confirmed; delivery may have occurred. Check before rerunning."
    cases = {
        "recovered-run": {"status": "aborted", "worker_outcome_unconfirmed": True},
        "legacy-run": {"status": "aborted"},
        "confirmed-run": {"status": "aborted", "worker_outcome_unconfirmed": False},
        "malformed-run": {"status": "aborted", "worker_outcome_unconfirmed": "true"},
        "successful-run": {"status": "success", "worker_outcome_unconfirmed": True},
        "active-run": {"status": "running", "worker_lease_expired": True},
    }
    sentinel = "Private error data must not be rendered"
    app = FastAPI()
    app.include_router(router)
    app.state.auth_manager = SimpleNamespace(
        get_username_for_token=lambda token: "fixture-owner" if token == "signed-in" else None,
    )

    def runs(owner, workflow_id, *, limit):
        assert (owner, workflow_id, limit) == ("fixture-owner", "orchard", 50)
        return {
            "schedule_state": {"status": "paused", "next_run": None},
            "runs": [
                {
                    "id": run_id,
                    "started_at": None,
                    "finished_at": None,
                    "error": sentinel,
                    **fields,
                }
                for run_id, fields in cases.items()
            ],
            "has_more": False,
        }

    app.state.gateway_workflow_views = SimpleNamespace(runs=runs)
    with TestClient(app, cookies={SESSION_COOKIE: "signed-in"}) as client:
        page = client.get("/workflows/orchard/runs")
    assert page.status_code == 200
    assert page.headers["Cache-Control"] == "private, no-store"
    assert sentinel not in page.text
    assert page.text.count(warning) == 1
    rows = dict(
        (run_id, next(row for row in page.text.split("</li>") if f"<code>{run_id}</code>" in row))
        for run_id in cases
    )
    assert warning in rows["recovered-run"]
    assert all(warning not in row for run_id, row in rows.items() if run_id != "recovered-run")
    assert "Worker lease expired; final outcome not confirmed." in rows["active-run"]
