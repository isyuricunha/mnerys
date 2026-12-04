#!/usr/bin/env python3
"""Unauthenticated smoke test for a trusted private native Mnerys preview."""
from __future__ import annotations

import argparse
from http.client import HTTPException
import json
from math import isfinite
import re
from urllib import error, parse, request


_COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", re.IGNORECASE | re.ASCII)


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _base_url(value: str) -> str:
    message = "Supply a trusted http(s) base URL without credentials, path, query or fragment"
    if not value.isascii() or any(not char.isprintable() or char.isspace() or char in "?#\\" for char in value):
        raise ValueError(message)
    try:
        parsed = parse.urlsplit(value)
        invalid = (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or parsed.port == 0
        )
    except ValueError:
        raise ValueError(message) from None
    if invalid:
        raise ValueError(message)
    return value.rstrip("/")


def _json_object(body: bytes) -> dict:
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def check_preview(base_url: str, timeout: float = 10, *, expect_source: str | None = None) -> dict:
    url = _base_url(base_url)
    if not isfinite(timeout) or timeout <= 0:
        raise ValueError("Timeout must be finite and positive")
    if expect_source is not None and not _COMMIT.fullmatch(expect_source):
        raise ValueError("Supply the full expected Git commit ID")

    # The operator selected a private preview endpoint. Do not proxy it or
    # validate a different origin via redirects.
    opener = request.build_opener(request.ProxyHandler({}), _NoRedirect())

    def get(path: str):
        accept = "application/json" if path.startswith("/api/") else "text/html"
        probe = request.Request(url + path, headers={"Accept": accept, "Cache-Control": "no-cache"})
        try:
            with opener.open(probe, timeout=timeout) as response:
                return response.status, response.read(128_000)
        except error.HTTPError as exc:
            with exc:
                return exc.code, b""
        except (HTTPException, OSError, ValueError):
            raise RuntimeError("Could not reach the selected preview") from None

    status, health = get("/api/health")
    if status != 200 or _json_object(health).get("status") != "healthy":
        raise RuntimeError("Health check failed")

    status, login = get("/login")
    if status != 200 or b"Mnerys" not in login:
        raise RuntimeError("Mnerys login HTML not available")

    status, _ = get("/api/ready")
    if status not in (401, 403):
        raise RuntimeError("Readiness endpoint is unexpectedly public or not reachable")

    result = {"health": "ok", "login": "ok", "readiness_auth": "enforced"}
    if expect_source is not None:
        status, payload = get("/api/version")
        reported = _json_object(payload).get("source_commit") if status == 200 else None
        if not isinstance(reported, str) or reported.lower() != expect_source.lower():
            raise RuntimeError("Preview source did not match the expected Git commit")
        result["source_commit"] = reported.lower()
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Check a trusted Mnerys private preview without logging secrets")
    parser.add_argument("--base-url", required=True, help="Private Tailscale address; not printed")
    parser.add_argument("--timeout", type=float, default=10)
    parser.add_argument("--expect-source", help="Full Git commit that the preview must report")
    args = parser.parse_args()
    try:
        result = check_preview(args.base_url, args.timeout, expect_source=args.expect_source)
    except (ValueError, RuntimeError) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
