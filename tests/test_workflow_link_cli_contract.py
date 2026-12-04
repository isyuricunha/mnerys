"""A terminal link requires the Gateway to confirm the requested workflow."""

import json

import httpx
import pytest

from mnerys_cli import commands
from mnerys_cli.cli import main
from mnerys_cli.client import GatewayClient


@pytest.mark.parametrize(
    "payload, link_allowed",
    [
        ({"runs": [], "has_more": False, "workflow_id": "garden"}, True),
        ({"runs": [], "has_more": False}, False),
        ({"runs": [], "has_more": False, "workflow_id": "kitchen"}, False),
    ],
    ids=("exact-workflow", "older-gateway", "different-workflow"),
)
def test_workflow_link_requires_current_exact_read_receipt(monkeypatch, tmp_path, capsys, payload, link_allowed):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("MNERYS_ENDPOINT", "https://fixture.invalid/mnerys")
    monkeypatch.setenv("MNERYS_TOKEN", "fixture-workflow-token")
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(commands, "GatewayClient", lambda endpoint, token, **kwargs: GatewayClient(
        endpoint, token, transport=httpx.MockTransport(respond), **kwargs,
    ))
    result = main(["workflows", "link", "garden", "--json"])
    assert (result == 0) is link_allowed
    output = capsys.readouterr()
    if link_allowed:
        assert json.loads(output.out) == {"url": "https://fixture.invalid/mnerys/workflows/garden/runs"}
        assert output.err == ""
    else:
        assert output.out == ""
    assert "fixture-workflow-token" not in output.out + output.err
    assert len(requests) == 1 and requests[0].method == "GET"
    assert requests[0].url.path == "/mnerys/api/v1/workflows/garden/runs"
    assert dict(requests[0].url.params) == {"limit": "1"}
    if "workflow_id" not in payload:
        assert main(["workflows", "runs", "garden", "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == payload


@pytest.mark.parametrize("fields", [
    {"schedule_state": {"status": "active", "next_run": None}},
    {"workflow_id": "kitchen", "schedule_state": {"status": "paused", "next_run": None}},
    {"workflow_id": "garden", "schedule_state": {"status": "paused", "next_run": "2090-12-03T21:06:00Z"}},
    {"workflow_id": "garden", "schedule_state": {"status": "active", "next_run": "2090-13-03T21:06:00Z"}},
    {"workflow_id": "garden", "schedule_state": {"status": "active"}},
])
def test_workflow_cli_refuses_unconfirmed_schedule_state(monkeypatch, tmp_path, capsys, fields):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("MNERYS_ENDPOINT", "https://fixture.invalid")
    monkeypatch.setenv("MNERYS_TOKEN", "fixture-workflow-token")

    def respond(_request):
        return httpx.Response(200, json={"runs": [], "has_more": False} | fields)

    monkeypatch.setattr(commands, "GatewayClient", lambda endpoint, token, **kwargs: GatewayClient(
        endpoint, token, transport=httpx.MockTransport(respond), **kwargs,
    ))
    assert main(["workflows", "runs", "garden", "--json"]) != 0
    actual = capsys.readouterr()
    assert actual.out == ""
    assert "invalid workflow view" in actual.err


@pytest.mark.parametrize("payload,valid", [
    ({"workflows": [], "has_more": False}, False),
    ({"workflows": [], "has_more": False, "status_filter": "active"}, False),
    ({"workflows": [{"id": "garden", "status": "active"}], "has_more": False, "status_filter": "paused"}, False),
    ({"workflows": [], "has_more": False, "status_filter": "paused"}, True),
])
def test_workflow_status_filter_requires_server_confirmation(payload, valid):
    def respond(request):
        assert request.method == "GET"
        assert dict(request.url.params) == {"limit": "1", "status": "paused"}
        return httpx.Response(200, json=payload)

    from mnerys_cli.errors import MnerysCliError

    with GatewayClient("https://fixture.invalid", "fixture", transport=httpx.MockTransport(respond)) as gateway:
        if valid:
            assert gateway.workflow_view("list", status_filter="paused", limit=1) == payload
        else:
            with pytest.raises(MnerysCliError, match="invalid workflow view"):
                gateway.workflow_view("list", status_filter="paused", limit=1)


@pytest.mark.parametrize("state, pending, valid", (
    ("queued", True, True), ("running", True, True), ("aborted", True, False),
    ("queued", False, False), ("queued", "true", False), ("queued", 1, False),
))
def test_workflow_history_cli_requires_a_valid_pending_receipt(state, pending, valid):
    from mnerys_cli.errors import MnerysCliError

    def respond(_request):
        return httpx.Response(200, json={
            "runs": [{"id": "run-1", "status": state, "stop_requested": pending}],
            "has_more": False, "workflow_id": "garden",
        })

    with GatewayClient("https://fixture.invalid", "fixture", transport=httpx.MockTransport(respond)) as gateway:
        if valid:
            result = gateway.workflow_view("runs", workflow_id="garden", limit=1)
            assert result["runs"][0]["stop_requested"] is True
        else:
            with pytest.raises(MnerysCliError, match="invalid workflow view"):
                gateway.workflow_view("runs", workflow_id="garden", limit=1)


@pytest.mark.parametrize("legacy", (True, False))
def test_workflow_cli_does_not_report_queue_admission_as_start(monkeypatch, tmp_path, capsys, legacy):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("MNERYS_ENDPOINT", "https://fixture.invalid")
    monkeypatch.setenv("MNERYS_TOKEN", "fixture-workflow-token")
    queued = "2090-12-03T21:06:00Z"
    row = {"id": "run-1", "status": "queued", "started_at": queued if legacy else None, "finished_at": None}
    if not legacy:
        row["queued_at"] = queued

    def respond(request):
        assert request.method == "GET"
        return httpx.Response(200, json={"runs": [row], "has_more": False, "workflow_id": "garden"})

    monkeypatch.setattr(commands, "GatewayClient", lambda endpoint, token, **kwargs: GatewayClient(
        endpoint, token, transport=httpx.MockTransport(respond), **kwargs,
    ))
    assert main(["workflows", "runs", "garden"]) == 0
    assert f"Queued: {queued}  Started: not recorded" in capsys.readouterr().out
    assert main(["workflows", "runs", "garden", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["runs"] == [row]


@pytest.mark.parametrize("row", (
    {"status": "running", "queued_at": "2090-12-03T21:06:00Z"},
    {"status": "queued", "queued_at": "2090-12-03T21:06:00Z", "started_at": "2090-12-03T21:06:00Z"},
    {"status": "queued", "queued_at": "2090-02-31T21:06:00Z"},
))
def test_workflow_cli_rejects_invalid_queue_timestamps(row):
    from mnerys_cli.errors import MnerysCliError

    transport = httpx.MockTransport(lambda _request: httpx.Response(200, json={
        "runs": [{"id": "run-1", **row}], "has_more": False, "workflow_id": "garden",
    }))
    with GatewayClient("https://fixture.invalid", "fixture", transport=transport) as gateway:
        with pytest.raises(MnerysCliError, match="invalid workflow view"):
            gateway.workflow_view("runs", workflow_id="garden", limit=1)


@pytest.mark.parametrize("row", [
    {"status": "running", "worker_lease_expired": "true"},
    {"status": "running", "worker_lease_expired": False},
    {"status": "aborted", "worker_lease_expired": True},
    {"status": "queued", "worker_lease_expired": True, "stop_requested": True},
])
def test_workflow_cli_refuses_contradictory_lease_state(row):
    from mnerys_cli.client import MnerysCliError

    response = httpx.Response(200, json={
        "runs": [{"id": "one", **row}], "has_more": False, "workflow_id": "garden",
    })
    with pytest.raises(MnerysCliError, match="invalid workflow view"):
        GatewayClient._require_workflow_view(response, "runs", 10, "garden")


def test_workflow_cli_distinguishes_recovered_worker_from_other_aborted_runs(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("MNERYS_ENDPOINT", "https://fixture.invalid")
    monkeypatch.setenv("MNERYS_TOKEN", "fixture-workflow-token")
    rows = [
        {"id": "recovered", "status": "aborted", "started_at": None, "finished_at": None,
         "worker_outcome_unconfirmed": True},
        {"id": "other-aborted", "status": "aborted", "started_at": None, "finished_at": None},
        {"id": "active-expired", "status": "running", "started_at": None, "finished_at": None,
         "worker_lease_expired": True},
    ]

    def respond(request):
        assert request.method == "GET"
        assert request.url.path == "/api/v1/workflows/garden/runs"
        return httpx.Response(200, json={"runs": rows, "has_more": False, "workflow_id": "garden"})

    monkeypatch.setattr(commands, "GatewayClient", lambda endpoint, token, **kwargs: GatewayClient(
        endpoint, token, transport=httpx.MockTransport(respond), **kwargs,
    ))
    assert main(["workflows", "runs", "garden"]) == 0
    out = capsys.readouterr()
    assert out.err == ""
    recovered, other, active = out.out.splitlines()
    assert recovered.startswith("recovered  aborted")
    assert recovered.endswith("Worker outcome not confirmed; delivery may have occurred. Check before rerunning.")
    assert other.startswith("other-aborted  aborted")
    assert "worker" not in other.lower()
    assert active.endswith("Worker lease expired; final outcome not confirmed.")
    assert "Check before rerunning" not in active

    assert main(["workflows", "runs", "garden", "--json"]) == 0
    out = capsys.readouterr()
    assert out.err == ""
    assert json.loads(out.out)["runs"] == rows


@pytest.mark.parametrize("status,flag", [
    ("aborted", False), ("aborted", 1), ("aborted", "true"), ("aborted", None),
    ("running", True), ("queued", True), ("completed", True),
])
def test_workflow_cli_refuses_invalid_recovered_worker_state(status, flag):
    from mnerys_cli.errors import MnerysCliError

    response = httpx.Response(200, json={
        "runs": [{"id": "one", "status": status, "worker_outcome_unconfirmed": flag}],
        "has_more": False, "workflow_id": "garden",
    })
    with pytest.raises(MnerysCliError, match="invalid workflow view"):
        GatewayClient._require_workflow_view(response, "runs", 10, "garden")


@pytest.mark.parametrize("view,key,tail", (
    ("list", "workflows", []),
    ("runs", "runs", ["garden"]),
    ("notifications", "notifications", []),
))
@pytest.mark.parametrize("rows,limit", (
    ([{"id": "first"}, {"id": "second"}], 1),
    ([{"id": "same"}, {"id": "same"}], 2),
    ([{}], 1),
    ([{"id": ""}], 1),
    ([{"id": " "}], 1),
    ([{"id": "run\nnotice"}], 1),
))
def test_cli_passive_workflow_rejects_ambiguous_page(monkeypatch, tmp_path, capsys, view, key, tail, rows, limit):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("MNERYS_ENDPOINT", "https://fixture.invalid")
    monkeypatch.setenv("MNERYS_TOKEN", "fixture-workflow-token")
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={key: rows, "has_more": False})

    monkeypatch.setattr(commands, "GatewayClient", lambda endpoint, token, **kwargs: GatewayClient(
        endpoint, token, transport=httpx.MockTransport(respond), **kwargs,
    ))
    assert main(["workflows", view, *tail, "--limit", str(limit), "--json"]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "invalid workflow view" in output.err
    assert len(requests) == 1 and requests[0].method == "GET"
    assert dict(requests[0].url.params) == {"limit": str(limit)}
