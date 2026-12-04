"""Tests for the native preview smoke script using stubs and loopback only."""
import importlib.util
from pathlib import Path
from http.client import IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib import error
import io
import json
import re
import subprocess

import pytest

from tests.helpers.accounts import new_fixture_password
from tests.test_mcp_native_live import _native_app

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/check_native_preview.py"
spec = importlib.util.spec_from_file_location("preview_smoke", SCRIPT)
smoke = importlib.util.module_from_spec(spec)
spec.loader.exec_module(smoke)


class StubResponse:
    def __init__(self, status, body):
        self.status = status
        self.body = body
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return False
    def read(self, size=None):
        return self.body if size is None else self.body[:size]


def test_authenticated_native_preview_smoke(monkeypatch):
    paths = []
    def urlopen(req, timeout=10):
        path = req.full_url.rsplit("/", 1)[-1]
        paths.append(path)
        assert req.get_header("Cache-control") == "no-cache"
        if path == "health":
            return StubResponse(200, b'{"status":"healthy"}')
        if path == "login":
            return StubResponse(200, b"<title>Mnerys</title>")
        raise error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"{}"))
    monkeypatch.setattr(smoke.request, "build_opener", lambda *_: type("FixtureOpener", (), {"open": staticmethod(urlopen)})())
    assert smoke.check_preview("http://example.com:52525") == {
        "health": "ok", "login": "ok", "readiness_auth": "enforced"
    }
    assert paths == ["health", "login", "ready"]


@pytest.mark.parametrize("url", [
    "file:///etc/passwd",
    "https://username:password@example.com",
    "http://example.com/path",
    "https://example.invalid/?environment=preview",
    "https://example.invalid/#preview",
    "https://example.invalid:0",
    "example.com",
])
def test_rejects_bad_base_urls(url, monkeypatch):
    def no_network(*_args):
        pytest.fail("An invalid base URL must be rejected before creating the HTTP client")
    monkeypatch.setattr(smoke.request, "build_opener", no_network)
    with pytest.raises(ValueError):
        smoke.check_preview(url)


def test_native_preview_docs_do_not_expose_internal_network_addresses():
    doc = (ROOT / "docs/deployment/NATIVE_PREVIEW.md").read_text(encoding="utf-8")
    assert "<TAILSCALE_HOST>" in doc and "<PREVIEW_PORT>" in doc
    assert "systemd" in doc
    assert "deploy with validation and rollback" in doc.lower()
    assert "automatically restore" in doc.lower()
    assert "scripts/deploy_native_preview.py" in doc
    assert "each rollout must be intentionally invoked" in doc.lower()
    assert "zero downtime" not in doc.lower()
    assert "blue-green" not in doc.lower()
    assert not re.search(r"\b100\.(?:\d{1,3}\.){2}\d{1,3}\b", doc)
    assert "/home/" not in doc


def test_preview_can_require_an_exact_reported_source(monkeypatch):
    commit = "c" * 40
    def open_fixture(req, timeout=10):
        path = req.full_url.rsplit("/", 1)[-1]
        if path == "health":
            return StubResponse(200, b'{"status":"healthy"}')
        if path == "login":
            return StubResponse(200, b"<title>Mnerys</title>")
        if path == "version":
            return StubResponse(200, json.dumps({"source_commit": commit}).encode())
        raise error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"{}"))

    monkeypatch.setattr(smoke.request, "build_opener", lambda *_: type("FixtureOpener", (), {"open": staticmethod(open_fixture)})())
    assert smoke.check_preview("http://example.invalid:52525", expect_source=commit)["source_commit"] == commit
    with pytest.raises(RuntimeError, match="source did not match"):
        smoke.check_preview("http://example.invalid:52525", expect_source="d" * 40)


def test_smoke_refuses_to_follow_a_redirect_to_a_different_path():
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            seen.append(self.path)
            self.send_response(302)
            self.send_header("Location", "/unexpected-login")
            self.send_header("Content-Length", "0")
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with pytest.raises(RuntimeError, match="Health check failed"):
                smoke.check_preview(f"http://127.0.0.1:{server.server_port}")
        finally:
            server.shutdown()
            thread.join(timeout=5)
    assert seen == ["/api/health"]


def test_smoke_verifies_the_source_of_an_authenticated_native_application(tmp_path):
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, timeout=5).strip()
    account = {"username": "fixture-preview-owner", "password": new_fixture_password()}
    # This is the native server witness; no CLI is invoked, so building a
    # CLI wheel and starting the separate Gateway fixture are unnecessary.
    with _native_app(None, tmp_path) as (web, _cli, endpoint):
        assert web.post("/api/auth/setup", json=account).status_code == 200
        assert smoke.check_preview(endpoint, expect_source=commit) == {
            "health": "ok", "login": "ok", "readiness_auth": "enforced", "source_commit": commit,
        }
        assert web.post("/api/auth/login", json=account).status_code == 200
        readiness = web.get("/api/ready")
        assert readiness.status_code == 200
        assert readiness.json()["ready"] is True
        checks = readiness.json()["checks"]
        assert checks["database"]["ok"] is True
        assert checks["data_dir"]["ok"] is True


def test_preview_failure_does_not_print_partial_transport_metadata(monkeypatch):
    def broken_open(*_args, **_kwargs):
        raise IncompleteRead(b"private diagnostic fixture detail")

    monkeypatch.setattr(smoke.request, "build_opener",
                        lambda *_: type("FixtureOpener", (), {"open": staticmethod(broken_open)})())
    with pytest.raises(RuntimeError, match="Could not reach the selected preview") as error:
        smoke.check_preview("http://example.invalid:52525")
    assert "private diagnostic fixture detail" not in str(error.value)
