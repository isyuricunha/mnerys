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
