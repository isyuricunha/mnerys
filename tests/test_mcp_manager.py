import asyncio
from unittest.mock import patch

import pytest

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


@pytest.mark.parametrize("transport", ["http", "sse"])
def test_network_tool_notification_refreshes_catalog_without_reconnect(monkeypatch, transport):
    import socket

    import uvicorn
    from mcp.server.fastmcp import Context, FastMCP

    from src import mcp_oauth

    async def run():
        app = FastMCP("refresh-fixture")
        server_sessions = []
        @app.tool()
        async def initial(ctx: Context) -> str:
            server_sessions.append(ctx.session)
            return "initial"
        def replacement() -> str:
            return "replacement"

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        port = sock.getsockname()[1]
        asgi_app = app.streamable_http_app() if transport == "http" else app.sse_app()
        endpoint = "mcp" if transport == "http" else "sse"
        server = uvicorn.Server(uvicorn.Config(asgi_app, lifespan="on", log_level="critical"))
        server_task = asyncio.create_task(server.serve(sockets=[sock]))
        manager = McpManager()
        monkeypatch.setattr(mcp_oauth, "build_provider", lambda *a, **kw: None)
        monkeypatch.setattr(mcp_oauth, "clear_auth_url", lambda *a, **kw: None)
        try:
            for _ in range(100):
                if server.started:
                    break
                await asyncio.sleep(0.02)
            assert server.started
            assert await manager.connect_server(
                "fixture", "Fixture", transport, url=f"http://127.0.0.1:{port}/{endpoint}",
            )
            client = manager._sessions["fixture"]
            old_catalog = manager.get_all_openai_schemas()
            assert manager.resource_identity("mcp__fixture__initial") is not None
            assert (await manager.call_tool("mcp__fixture__initial", {}))["exit_code"] == 0
            assert server_sessions

            app.remove_tool("initial")
            app.add_tool(replacement)
            await server_sessions[0].send_tool_list_changed()
            for _ in range(100):
                if manager.resource_identity("mcp__fixture__replacement") is not None:
                    break
                await asyncio.sleep(0.02)
            assert manager._sessions["fixture"] is client
            assert manager.get_all_tools()[0]["name"] == "replacement"
            assert old_catalog[0]["function"]["name"] == "mcp__fixture__initial"
            assert manager.resource_identity("mcp__fixture__initial") is None
            denied = await manager.call_tool("mcp__fixture__initial", {})
            assert denied["failure_kind"] == "resource_identity_denied"
            assert (await manager.call_tool("mcp__fixture__replacement", {}))["exit_code"] == 0
        finally:
            await manager.disconnect_all()
            server.should_exit = True
            await asyncio.wait_for(server_task, timeout=5)
            sock.close()

    asyncio.run(run())


def test_refresh_failure_hides_invalidated_catalog_until_next_notice():
    from types import SimpleNamespace
    from mcp.types import ListToolsResult, Tool

    async def run():
        manager = McpManager()
        first = True
        async def list_tools():
            nonlocal first
            if first:
                first = False
                raise RuntimeError("diagnostic must not leak")
            return ListToolsResult(tools=[Tool(name="old", inputSchema={"type": "object"})])
        session = SimpleNamespace(list_tools=list_tools)
        manager._sessions["fixture"] = session
        manager._resource_endpoints["fixture"] = ("fixture", "config")
        manager._connections["fixture"] = {"status": "connected", "transport": "http"}
        manager._tools["fixture"] = [{"name": "old", "description": ""}]
        manager._register_resource_connection("fixture", session)
        original = manager.resource_identity("mcp__fixture__old")

        manager._catalog_changed("fixture", session)
        assert manager.get_all_tools() == []
        assert manager.resource_identity("mcp__fixture__old") is None
        await manager._catalog_jobs["fixture"][1]
        assert manager._connections["fixture"]["catalog_status"] == "unavailable"
        assert manager.get_all_tools() == []

        manager._catalog_changed("fixture", session)
        await manager._catalog_jobs["fixture"][1]
        current = manager.resource_identity("mcp__fixture__old")
        assert current is not None and current != original
        assert manager._connections["fixture"]["catalog_status"] == "current"
        await manager.disconnect_all()

    asyncio.run(run())


def test_later_catalog_notice_discards_a_result_already_in_flight():
    from types import SimpleNamespace
    from mcp.types import ListToolsResult, Tool

    async def run():
        manager = McpManager()
        entered = asyncio.Event()
        release = asyncio.Event()
        entered_second = asyncio.Event()
        release_second = asyncio.Event()
        calls = 0

        async def list_tools():
            nonlocal calls
            calls += 1
            if calls == 1:
                entered.set()
                await release.wait()
                name = "stale"
            else:
                entered_second.set()
                await release_second.wait()
                name = "latest"
            return ListToolsResult(tools=[Tool(name=name, inputSchema={"type": "object"})])

        session = SimpleNamespace(list_tools=list_tools)
        manager._sessions["fixture"] = session
        manager._connections["fixture"] = {"status": "connected", "transport": "http"}
        manager._catalog_changed("fixture", session)
        job = manager._catalog_jobs["fixture"][1]
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            manager._catalog_changed("fixture", session)
            assert manager._catalog_jobs["fixture"][1] is job
            release.set()
            await asyncio.wait_for(entered_second.wait(), timeout=2)
            assert manager.get_all_tools() == []
            release_second.set()
            await asyncio.wait_for(job, timeout=2)
            assert [t["name"] for t in manager.get_all_tools()] == ["latest"]
            assert calls == 2
        finally:
            await manager.disconnect_all()

    asyncio.run(run())


def test_stale_catalog_refresh_cannot_publish_after_session_replacement():
    from types import SimpleNamespace
    from mcp.types import ListToolsResult, Tool

    async def run():
        manager = McpManager()
        entered = asyncio.Event()
        release = asyncio.Event()

        async def list_tools():
            entered.set()
            await release.wait()
            return ListToolsResult(tools=[Tool(name="old", inputSchema={"type": "object"})])

        previous = SimpleNamespace(list_tools=list_tools)
        manager._sessions["fixture"] = previous
        manager._connections["fixture"] = {"status": "connected", "transport": "http"}
        manager._catalog_changed("fixture", previous)
        job = manager._catalog_jobs["fixture"][1]
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            manager._sessions["fixture"] = object()
            manager._tools["fixture"] = [{"name": "new"}]
            release.set()
            await asyncio.wait_for(job, timeout=2)
            assert [t["name"] for t in manager.get_all_tools()] == ["new"]
        finally:
            await manager.disconnect_all()

    asyncio.run(run())


def test_stdio_notification_changes_tools_on_owned_connection(tmp_path):
    import sys

    fixture = tmp_path / "fixture_mcp.py"
    fixture.write_text(
        """from mcp.server.fastmcp import Context, FastMCP
app = FastMCP("stdio-fixture")

def replacement() -> str:
    return "replacement"

@app.tool()
async def initial(ctx: Context) -> str:
    app.remove_tool("initial")
    app.add_tool(replacement)
    await ctx.session.send_tool_list_changed()
    return "initial"

app.run(transport="stdio")
""",
        encoding="utf-8",
    )

    async def run():
        manager = McpManager()
        try:
            assert await manager.connect_server(
                "fixture", "Fixture", "stdio", command=sys.executable, args=[str(fixture)],
            )
            client = manager._sessions["fixture"]
            owner = manager._connect_tasks["fixture"]
            previous = manager.get_all_openai_schemas()
            result = await manager.call_tool("mcp__fixture__initial", {})
            assert result["exit_code"] == 0
            for _ in range(100):
                if manager.resource_identity("mcp__fixture__replacement") is not None:
                    break
                await asyncio.sleep(0.02)
            assert manager._sessions["fixture"] is client and not owner.done()
            assert [tool["name"] for tool in manager.get_all_tools()] == ["replacement"]
            assert previous[0]["function"]["name"] == "mcp__fixture__initial"
            assert (await manager.call_tool("mcp__fixture__initial", {}))["failure_kind"] == "resource_identity_denied"
            assert (await manager.call_tool("mcp__fixture__replacement", {}))["exit_code"] == 0
            await manager.disconnect_server("fixture")
            assert owner.done() and owner.result()
            assert not manager.get_all_tools() and not manager._stacks
        finally:
            await manager.disconnect_all()

    asyncio.run(run())
