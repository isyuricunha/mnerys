"""Smoke-test the installed FastAPI HTTP middleware, not just its package metadata."""

import httpx
import pytest
from fastapi import FastAPI


@pytest.mark.asyncio
async def test_default_fastapi_middleware_serves_http_with_resolved_dependencies():
    app = FastAPI()

    @app.get("/health")
    async def health():
        return {"ready": True}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost",
    ) as browser:
        response = await browser.get("/health")

    assert response.status_code == 200
    assert response.json() == {"ready": True}
