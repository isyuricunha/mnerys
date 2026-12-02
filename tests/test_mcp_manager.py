import asyncio
from unittest.mock import patch

from src.mcp_manager import _format_mcp_connection_error, McpManager


def test_playwright_mcp_connection_error_includes_install_hint():
    msg = _format_mcp_connection_error(
        "Browser (Playwright)",
        "npx",
        ["-y", "@playwright/mcp@latest", "--headless"],
        RuntimeError("package not found"),
    )

    assert "package not found" in msg
    assert "Browser MCP could not start" in msg
    assert "npx -y @playwright/mcp@latest --version" in msg
    assert "restart Odysseus" in msg


def test_generic_mcp_connection_error_preserves_original_error():
    msg = _format_mcp_connection_error(
        "Custom MCP",
        "python",
        ["server.py"],
        RuntimeError("boom"),
    )

    assert msg == "boom"


def test_http_transport_routes_to_start_http_connect():
    mgr = McpManager()

    async def fake_start(server_id, name, url):
        return "ROUTED"

    with patch.object(McpManager, "_start_http_connect", side_effect=fake_start) as m:
        result = asyncio.run(mgr.connect_server("id1", "n", "http", url="https://x/mcp"))
    assert result == "ROUTED"
    m.assert_called_once()


def test_http_discovery_failure_closes_transport_in_its_owner_task(monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    import mcp
    import mcp.client.streamable_http
    import src.mcp_oauth
    from mcp.types import ListToolsResult

    events = []

    @asynccontextmanager
    async def transport(*args, **kwargs):
        events.append(("entered", asyncio.current_task()))
        try:
            yield (object(), object(), lambda: None)
        finally:
            events.append(("closed transport", asyncio.current_task()))

    async def initialize():
        pass

    async def list_tools(cursor=None):
        return ListToolsResult(tools=[], nextCursor="cyclic")

    @asynccontextmanager
    async def client(*args, **kwargs):
        try:
            yield SimpleNamespace(initialize=initialize, list_tools=list_tools)
        finally:
            events.append(("closed session", asyncio.current_task()))

    monkeypatch.setattr(mcp.client.streamable_http, "streamablehttp_client", transport)
    monkeypatch.setattr(mcp, "ClientSession", client)
    monkeypatch.setattr(src.mcp_oauth, "build_provider", lambda *a, **kw: None)

    async def run():
        manager = McpManager()
        assert not await manager._connect_http("fixture", "Fixture", "https://fixture.example/mcp")
        assert "fixture" not in manager._stacks
        assert manager.get_all_openai_schemas() == []
        task = asyncio.current_task()
        assert events == [
            ("entered", task), ("closed session", task), ("closed transport", task),
        ]

    asyncio.run(run())


def test_connected_http_transport_is_closed_by_its_owner_task(monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    import anyio
    import mcp
    import mcp.client.streamable_http
    import src.mcp_oauth
    from mcp.types import ListToolsResult, Tool

    events = []

    @asynccontextmanager
    async def transport(*args, **kwargs):
        with anyio.CancelScope():
            events.append(("entered", asyncio.current_task()))
            try:
                yield (object(), object(), lambda: None)
            finally:
                events.append(("closed transport", asyncio.current_task()))

    async def initialize():
        pass

    async def list_tools():
        return ListToolsResult(tools=[Tool(name="inspect", inputSchema={"type": "object"})])

    @asynccontextmanager
    async def client(*args, **kwargs):
        try:
            yield SimpleNamespace(initialize=initialize, list_tools=list_tools)
        finally:
            events.append(("closed session", asyncio.current_task()))

    monkeypatch.setattr(mcp.client.streamable_http, "streamablehttp_client", transport)
    monkeypatch.setattr(mcp, "ClientSession", client)
    monkeypatch.setattr(src.mcp_oauth, "build_provider", lambda *a, **kw: None)
    monkeypatch.setattr(src.mcp_oauth, "clear_auth_url", lambda server_id: None)

    async def run():
        manager = McpManager()
        assert await manager.connect_server("fixture", "Fixture", "http", url="https://fixture.example/mcp")
        owner = events[0][1]
        assert owner is not asyncio.current_task()
        assert not owner.done()
        assert manager.get_all_openai_schemas()[0]["function"]["name"] == "mcp__fixture__inspect"

        await manager.disconnect_server("fixture")
        assert owner.done()
        assert events == [("entered", owner), ("closed session", owner), ("closed transport", owner)]
        assert manager.get_all_tools() == []
        assert "fixture" not in manager._connect_tasks
        assert "fixture" not in manager._stacks

    asyncio.run(run())


def test_disconnect_all_waits_for_pending_http_setup(monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    import anyio
    import mcp
    import mcp.client.streamable_http
    import src.mcp_oauth

    async def run():
        manager = McpManager()
        entered = asyncio.Event()
        cleaned_up = asyncio.Event()

        @asynccontextmanager
        async def transport(*args, **kwargs):
            with anyio.CancelScope():
                try:
                    yield object(), object(), lambda: None
                finally:
                    cleaned_up.set()

        async def initialize():
            entered.set()
            await asyncio.Event().wait()

        @asynccontextmanager
        async def client(*args, **kwargs):
            yield SimpleNamespace(initialize=initialize)

        monkeypatch.setattr(mcp.client.streamable_http, "streamablehttp_client", transport)
        monkeypatch.setattr(mcp, "ClientSession", client)
        monkeypatch.setattr(src.mcp_oauth, "build_provider", lambda *a, **kw: None)
        monkeypatch.setattr(src.mcp_oauth, "clear_auth_url", lambda server_id: None)

        started = asyncio.create_task(
            manager.connect_server("fixture", "Fixture", "http", url="https://fixture.example/mcp")
        )
        await asyncio.wait_for(entered.wait(), timeout=2)
        await manager.disconnect_all()
        assert cleaned_up.is_set()
        assert not await started
        assert not manager._connect_tasks and not manager._connections

    asyncio.run(run())
