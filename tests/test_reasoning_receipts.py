"""Account reasoning reads/writes must not infer a successful Gateway reply."""

import asyncio

import httpx
import pytest

from tests.test_global_reasoning_clients import cli_modules


@pytest.mark.parametrize("operation, response_content, expected", [
    ("reasoning", b"not JSON", "invalid reasoning preference"),
    ("reasoning", b"[]", "invalid reasoning preference"),
    ("reasoning", b'{"effort": "unknown"}', "invalid reasoning preference"),
    ("reasoning", b"{}", "invalid reasoning preference"),
    ("set_reasoning", b'{"effort": "low"}', "did not confirm"),
])
def test_terminal_reasoning_requires_confirmed_receipt(cli_modules, operation, response_content, expected):
    from mnerys_cli.errors import MnerysCliError

    sync_client, async_client = cli_modules
    calls = []

    def send(request):
        calls.append((request.method, request.url.path))
        return httpx.Response(200, content=response_content)

    args = ("max",) if operation == "set_reasoning" else ()
    with sync_client("http://gateway.example", "fixture", transport=httpx.MockTransport(send)) as client:
        with pytest.raises(MnerysCliError, match=expected):
            getattr(client, operation)(*args)

    async def check_async():
        client = async_client("http://gateway.example", "fixture", transport=httpx.MockTransport(send))
        try:
            with pytest.raises(MnerysCliError, match=expected):
                await getattr(client, operation)(*args)
        finally:
            await client.close()

    asyncio.run(check_async())
    method = "PUT" if args else "GET"
    assert calls == [(method, "/api/v1/reasoning")] * 2


@pytest.mark.parametrize(("requested", "saved"), [("max", "max"), (" ULTRA ", "max"), ("none", "off"), ("default", "auto")])
def test_terminal_reasoning_accepts_exact_normalized_confirmation(cli_modules, requested, saved):
    sync_client, _ = cli_modules

    def send(request):
        assert request.url.path == "/api/v1/reasoning"
        return httpx.Response(200, json={"effort": saved})

    with sync_client("http://gateway.example", "fixture", transport=httpx.MockTransport(send)) as client:
        assert client.set_reasoning(requested) == {"effort": saved}
