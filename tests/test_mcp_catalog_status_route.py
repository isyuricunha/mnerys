from types import SimpleNamespace

from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from routes.mcp import mcp_routes
from src.mcp_manager import McpManager


def test_server_list_reports_refresh_state_and_counts_only_current_tools(monkeypatch):
    srv = SimpleNamespace(
        id="fixture", name="Fixture", transport="http", command=None, args=None,
        env=None, url="https://fixture.example/mcp", is_enabled=True,
        oauth_config=None, disabled_tools='["gone", "blocked"]',
    )
    monkeypatch.setattr(mcp_routes, "SessionLocal", lambda: SimpleNamespace(
        query=lambda _: SimpleNamespace(all=lambda: [srv]), close=lambda: None,
    ))
    def require_admin(request):
        from fastapi import HTTPException
        if request.headers.get("x-fixture-admin") != "1":
            raise HTTPException(403, "Admin required")

    monkeypatch.setattr(mcp_routes, "require_admin", require_admin)
    monkeypatch.setattr(mcp_routes, "router", APIRouter(prefix="/api/mcp"))

    manager = McpManager()
    manager._connections["fixture"] = {
        "status": "connected", "transport": "http", "catalog_status": "refreshing", "tool_count": 0,
    }
    mcp_routes.setup_mcp_routes(manager)
    app = FastAPI()
    app.include_router(mcp_routes.router)
    with TestClient(app) as client:
        assert client.get("/api/mcp/servers").status_code == 403
        def read():
            response = client.get("/api/mcp/servers", headers={"x-fixture-admin": "1"})
            assert response.status_code == 200
            return response.json()[0]

        refreshing = read()
        assert refreshing["status"] == "connected"
        assert refreshing["catalog_status"] == "refreshing"
        assert refreshing["tool_count"] == refreshing["enabled_tool_count"] == 0

        manager._tools["fixture"] = [{"name": "new"}, {"name": "blocked"}]
        manager._connections["fixture"].update(catalog_status="current", tool_count=2)
        current = read()
        assert current["catalog_status"] == "current"
        assert current["tool_count"] == 2
        assert current["disabled_tool_count"] == current["enabled_tool_count"] == 1
        assert srv.disabled_tools == '["gone", "blocked"]'
