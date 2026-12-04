"""Authenticated server management against a disposable loopback MCP server."""

import asyncio
import socket
from types import SimpleNamespace

from fastapi import APIRouter, FastAPI
import httpx
from mcp.server.fastmcp import Context, FastMCP
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
import uvicorn

from core import middleware
from core.database import McpServer
from routes.mcp import mcp_routes
from src import mcp_oauth
from src.mcp_manager import McpManager


@pytest.mark.asyncio
async def test_web_mcp_add_refresh_disable_and_delete_preserve_owned_connection(monkeypatch, tmp_path):
    fixture = FastMCP("local-status-fixture")
    server_sessions = []

    @fixture.tool()
    async def version_status(ctx: Context) -> str:
        server_sessions.append(ctx.session)
        return "fixture version 1"

    def current_health() -> str:
        return "fixture healthy"

    db_engine = create_engine(f"sqlite:///{tmp_path / 'mcp-lifecycle.sqlite'}")
    McpServer.__table__.create(bind=db_engine)
    monkeypatch.setattr(mcp_routes, "SessionLocal", sessionmaker(bind=db_engine))
    monkeypatch.setattr(mcp_routes, "router", APIRouter(prefix="/api/mcp"))
    monkeypatch.setattr(middleware, "auth_disabled", lambda: False)
    monkeypatch.setattr(mcp_oauth, "build_provider", lambda *args, **kwargs: None)
    monkeypatch.setattr(mcp_oauth, "clear_auth_url", lambda *args, **kwargs: None)
    manager = McpManager()
    mcp_routes.setup_mcp_routes(manager)

    app = FastAPI()
    app.state.auth_manager = SimpleNamespace(is_configured=True, is_admin=lambda user: user == "fixture-admin")

    @app.middleware("http")
    async def fixture_credentials(request, call_next):
        # Only the server-side principal is simulated. The actual application's
        # admin guard is responsible for authorization in every route.
        request.state.current_user = request.headers.get("X-Test-Identity")
        return await call_next(request)

    app.include_router(mcp_routes.router)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    localhost = f"http://127.0.0.1:{listener.getsockname()[1]}/mcp"
    server = uvicorn.Server(uvicorn.Config(fixture.streamable_http_app(), lifespan="on", log_level="critical"))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    origin = "/api/mcp/servers"
    admin = {"X-Test-Identity": "fixture-admin"}
    member = {"X-Test-Identity": "ordinary-member"}
    request = {"name": "Local status fixture", "transport": "http", "url": localhost}
    try:
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(0.02)
        assert server.started
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local-web") as http:
            assert (await http.get(origin)).status_code == 403
            assert (await http.post(origin, data=request, headers=member)).status_code == 403
            assert (await http.get(origin, headers=admin)).json() == []

            added = await http.post(origin, data=request, headers=admin)
            assert added.status_code == 200 and added.json()["connected"] is True
            identifier = added.json()["id"]
            target = origin + "/" + identifier
            tool_url = target + "/tools"
            original_session = manager._sessions[identifier]
            original_catalog = manager.get_all_openai_schemas()
            assert [row["name"] for row in (await http.get(tool_url, headers=admin)).json()] == ["version_status"]
            assert (await http.get(tool_url, headers=member)).status_code == 403
            assert (await http.patch(tool_url, headers=member, json={"disabled": ["version_status"]})).status_code == 403
            assert (await manager.call_tool(f"mcp__{identifier}__version_status", {}))["exit_code"] == 0
            assert len(server_sessions) == 1

            disabled = await http.patch(tool_url, headers=admin, json={"disabled": ["version_status"]})
            assert disabled.status_code == 200 and disabled.json()["disabled_count"] == 1
            listed = (await http.get("/api/mcp/tools", headers=admin)).json()
            assert [(row["name"], row["is_disabled"]) for row in listed] == [("version_status", True)]
            assert manager.get_all_openai_schemas(mcp_routes._load_disabled_map()) == []
            fixture.add_tool(current_health)
            await server_sessions[0].send_tool_list_changed()
            for _ in range(120):
                visible = (await http.get("/api/mcp/tools", headers=admin)).json()
                if [item["name"] for item in visible if not item["is_disabled"]] == ["current_health"]:
                    break
                await asyncio.sleep(0.02)
            else:
                pytest.fail("The Web catalog did not receive the MCP list change")
            assert manager._sessions[identifier] is original_session
            assert [entry["function"]["name"] for entry in original_catalog] == [f"mcp__{identifier}__version_status"]
            visible_admin = (await http.get(tool_url, headers=admin)).json()
            assert {row["name"]: row["is_disabled"] for row in visible_admin} == {
                "version_status": True, "current_health": False,
            }

            assert (await http.patch(target, data={"is_enabled": "false"}, headers=member)).status_code == 403
            shutdown = await http.patch(target, data={"is_enabled": "false"}, headers=admin)
            assert shutdown.status_code == 200 and shutdown.json()["is_enabled"] is False
            assert (await http.get("/api/mcp/tools", headers=admin)).json() == []
            disabled_server = (await http.get(origin, headers=admin)).json()[0]
            assert disabled_server["id"] == identifier and disabled_server["status"] == "disconnected"
            enabled = await http.patch(target, data={"is_enabled": "true"}, headers=admin)
            assert enabled.status_code == 200 and enabled.json()["is_enabled"] is True
            current = (await http.get("/api/mcp/tools", headers=admin)).json()
            assert [row["name"] for row in current if not row["is_disabled"]] == ["current_health"]
            assert [entry["function"]["name"] for entry in manager.get_all_openai_schemas(
                mcp_routes._load_disabled_map(),
            )] == [f"mcp__{identifier}__current_health"]
            assert manager._sessions[identifier] is not original_session
            assert (await http.delete(target, headers=member)).status_code == 403
            assert (await http.delete(target, headers=admin)).status_code == 200
            assert (await http.get(origin, headers=admin)).json() == []
            assert not manager._sessions
    finally:
        try:
            await manager.disconnect_all()
        finally:
            server.should_exit = True
            try:
                await asyncio.wait_for(task, timeout=5)
            finally:
                listener.close()
                db_engine.dispose()
