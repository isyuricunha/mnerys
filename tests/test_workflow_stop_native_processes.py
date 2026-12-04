"""A native Gateway and a separate scheduler process share an exact stop receipt."""

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest

import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import ScheduledTask, TaskRun, TaskRunControl, TaskRunLease
from tests.helpers.accounts import new_fixture_password
from tests.test_mcp_native_live import _native_app
from tests.test_mnerys_cli_live_gateway import REPO, _profile_env, live_env


_WORKER = """
import asyncio
from pathlib import Path

from core.database import ScheduledTask, SessionLocal
from src import task_run_leases
from src.task_scheduler import TaskScheduler

async def run():
    scheduler = TaskScheduler(None)
    async def inert_action(_task, run_id):
        pending = Path("worker-ready.tmp")
        pending.write_text(run_id)
        pending.replace("worker-ready")
        await asyncio.Future()
    async def next_heartbeat(delay):
        assert delay == task_run_leases.HEARTBEAT_SECONDS
        while not Path("worker-release").is_file():
            await asyncio.sleep(0.02)
    scheduler._execute_action = inert_action
    task_run_leases.wait_heartbeat = next_heartbeat
    with SessionLocal() as db:
        due_at = db.get(ScheduledTask, "orchard").next_run
    await scheduler._execute_task("orchard", scheduled_for=due_at, bypass_model_slot=True)

asyncio.run(run())
"""


@pytest.mark.parametrize("worker_outcome", ("cooperative", "disappears"))
def test_native_gateway_and_worker_share_the_stop_receipt_with_installed_cli(live_env, tmp_path, worker_outcome):
    account = {"username": "stop-process-owner", "password": new_fixture_password()}
    with _native_app(live_env["entry"], tmp_path) as (web, cli, endpoint):
        assert web.post("/api/auth/setup", json=account).status_code == 200
        assert web.post("/api/auth/login", json=account).status_code == 200
        grant = web.post("/api/tokens", data={"name": "Run history only", "profile": "chat"})
        assert grant.status_code == 200 and grant.json()["scopes"] == ["chat"]
        token = grant.json()["token"]
        cli("connect", "--endpoint", endpoint, "--token-stdin", "--verify", secret=token)

        url = f"sqlite:///{tmp_path / 'native' / 'app.db'}"
        engine = create_engine(url)
        try:
            with sessionmaker(bind=engine).begin() as db:
                db.add(ScheduledTask(id="orchard", owner=account["username"], name="Inert orchard action",
                                     task_type="action", action="fixture-status", status="active",
                                     schedule="once", trigger_type="schedule",
                                     next_run=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=1)))
        finally:
            engine.dispose()

        env = {
            "PATH": os.environ.get("PATH", os.defpath), **_profile_env(tmp_path),
            "PYTHONPATH": os.pathsep.join((str(tmp_path / "loopback-only"), str(REPO))),
            "DATABASE_URL": url, "ODYSSEUS_DATA_DIR": str(tmp_path / "native"),
            "PYTHON_DOTENV_DISABLED": "1", "ODYSSEUS_DISABLE_MCP": "1",
            "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
        }
        ready = tmp_path / "worker-ready"
        release = tmp_path / "worker-release"
        log = tmp_path / "isolated-worker.log"
        with log.open("w", encoding="utf-8") as output:
            worker = subprocess.Popen([sys.executable, "-c", _WORKER], cwd=tmp_path, env=env,
                                      stdout=output, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 15
            while not ready.is_file() and worker.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            assert ready.is_file(), log.read_text(errors="replace")
            run_id = ready.read_text()
            stop = "/api/tasks/orchard/stop"
            with httpx.Client(base_url=endpoint, trust_env=False, timeout=5) as paired:
                assert paired.post(stop, params={"run_id": run_id}, headers={
                    "Authorization": f"Bearer {token}", "Origin": endpoint, "Sec-Fetch-Site": "same-origin",
                }).status_code in (302, 303, 401, 403)
            requested = web.post(stop, params={"run_id": run_id})
            assert requested.status_code == 202 and requested.json()["run_id"] == run_id
            assert worker.poll() is None

            def read_cli():
                runs = json.loads(cli("workflows", "runs", "orchard", "--json"))["runs"]
                assert len(runs) == 1 and runs[0]["id"] == run_id
                return runs[0]

            history = "/workflows/orchard/runs"
            pending = read_cli()
            assert pending["status"] == "running" and pending["stop_requested"] is True
            assert "worker_outcome_unconfirmed" not in pending
            assert "Stop requested; waiting for the worker." in web.get(history).text
            if worker_outcome == "cooperative":
                release.touch()
                assert worker.wait(timeout=15) == 0, log.read_text(errors="replace")
            else:
                # Kill only the owned inert fixture. Advance its lease expiry
                # directly instead of sleeping through the production timeout.
                worker.kill()
                assert worker.wait(timeout=5) != 0
                engine = create_engine(url)
                try:
                    with sessionmaker(bind=engine).begin() as db:
                        db.get(TaskRunLease, run_id).expires_epoch = 1
                    expired = read_cli()
                    assert expired["status"] == "running" and expired["worker_lease_expired"] is True
                    assert "stop_requested" not in expired
                    assert "worker_outcome_unconfirmed" not in expired
                    message = "Worker lease expired; final outcome not confirmed."
                    assert message in cli("workflows", "runs", "orchard")
                    assert message in web.get(history).text

                    # Fresh process, same startup recovery routine and database;
                    # its second pass must be a no-op. No action dispatch.
                    subprocess.run(
                        [sys.executable, "-c", (
                            "from src.task_scheduler import TaskScheduler; "
                            "s = TaskScheduler(None); "
                            "assert s._recover_task_runs(include_legacy=True); "
                            "assert s._recover_task_runs(include_legacy=True)"
                        )],
                        cwd=tmp_path, env=env, timeout=20, check=True, capture_output=True,
                    )
                    with sessionmaker(bind=engine)() as db:
                        assert db.query(TaskRun).count() == 1
                        run = db.get(TaskRun, run_id)
                        assert run.finished_at is not None and "delivery may have occurred" in run.error
                        task = db.get(ScheduledTask, "orchard")
                        assert task.status == "paused" and task.next_run is None
                        assert db.get(TaskRunLease, run_id) is None
                        assert db.get(TaskRunControl, run_id) is None
                finally:
                    engine.dispose()
            ended = read_cli()
            assert ended["status"] == "aborted" and "stop_requested" not in ended
            assert "worker_lease_expired" not in ended
            if worker_outcome == "disappears":
                assert ended.get("worker_outcome_unconfirmed") is True
                schedule = json.loads(cli("workflows", "runs", "orchard", "--json"))["schedule_state"]
                assert schedule == {"status": "paused", "next_run": None}
            final = web.get(history)
            assert final.status_code == 200 and run_id in final.text and "<strong>aborted</strong>" in final.text
            assert "Stop requested; waiting for the worker." not in final.text
        finally:
            if worker.poll() is None:
                worker.terminate()
                try:
                    worker.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    worker.kill()
                    worker.wait(timeout=5)

    # A new Gateway process, new client session and new CLI profile all read
    # the same durable run. The token retains its original read-only policy.
    with _native_app(live_env["entry"], tmp_path / "reopened", data_dir=tmp_path / "native") as (
        web, cli, endpoint,
    ):
        assert web.post("/api/auth/login", json=account).status_code == 200
        cli("connect", "--endpoint", endpoint, "--token-stdin", "--verify", secret=token)
        payload = json.loads(cli("workflows", "runs", "orchard", "--json"))
        assert len(payload["runs"]) == 1
        run = payload["runs"][0]
        assert run["id"] == run_id and run["status"] == "aborted"
        assert "stop_requested" not in run and "worker_lease_expired" not in run

        web_page = web.get(history)
        assert web_page.status_code == 200
        web_message = "Worker stopped responding; final outcome not confirmed."
        cli_message = "Worker outcome not confirmed; delivery may have occurred."
        cli_view = cli("workflows", "runs", "orchard")
        if worker_outcome == "disappears":
            assert run.get("worker_outcome_unconfirmed") is True
            assert payload["schedule_state"] == {"status": "paused", "next_run": None}
            assert web_message in web_page.text and cli_message in cli_view
            for view in (web_page.text, cli_view):
                assert "Check before rerunning." in view
                assert "Worker ownership expired while task was running" not in view
        else:
            assert "worker_outcome_unconfirmed" not in run
            assert web_message not in web_page.text and cli_message not in cli_view
