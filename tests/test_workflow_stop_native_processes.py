"""A native Gateway and a separate scheduler process share an exact stop receipt."""

import json
import os
import subprocess
import sys
import time

import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import ScheduledTask
from tests.test_mcp_native_live import _native_app
from tests.test_mnerys_cli_live_gateway import REPO, _profile_env, live_env


_WORKER = """
import asyncio
from pathlib import Path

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
    await scheduler._execute_task("orchard", bypass_model_slot=True)

asyncio.run(run())
"""


def test_native_gateway_and_worker_confirm_the_same_stop_as_the_installed_cli(live_env, tmp_path):
    account = {"username": "stop-process-owner", "password": "Local-Fixture-Only-73!"}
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
                                     task_type="action", action="fixture-status", status="active"))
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
            assert "Stop requested; waiting for the worker." in web.get(history).text
            release.touch()
            assert worker.wait(timeout=15) == 0, log.read_text(errors="replace")
            ended = read_cli()
            assert ended["status"] == "aborted" and "stop_requested" not in ended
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
