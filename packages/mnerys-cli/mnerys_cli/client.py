"""The authenticated Gateway API client used by every mnerys command.

This is transport only: it never imports the server, the database or the
agent loop, and it never renders decisions for approvals.
"""

import json
import re
from datetime import datetime
from typing import Any, Self
from urllib.parse import quote

import httpx

from mnerys_cli.errors import AuthError, MnerysCliError

EVENTS_URL = "/api/v1/turns/{turn_id}/events"
_BUILD_VERSION = re.compile(
    r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)
_BUILD_COMMIT = re.compile(r"[0-9A-Fa-f]{7,64}")
_MAX_BUILD_BYTES = 4096
_SAVED_TURN_STATES = frozenset({
    "running", "completed", "failed", "cancelled", "interrupted", "awaiting_approval",
    "approval_decided",
})
# Gateways can fall back to an exact, still in-process typed run with legacy states.
_TURN_SNAPSHOT_STATES = _SAVED_TURN_STATES | {"done", "error", "stopped"}

_TERMINAL_APPROVAL_STATES = frozenset({"consumed", "denied", "expired", "superseded"})

_ACCOUNT_REASONING_LEVELS = frozenset({"auto", "off", "low", "medium", "high", "max"})
_ACCOUNT_REASONING_ALIASES = {"": "auto", "default": "auto", "none": "off", "xhigh": "max", "ultra": "max"}


class GatewayClient:
    def __init__(
        self, endpoint: str, token: str | None, *, timeout: float = 60.0,
        transport: Any = None,
    ):
        if not endpoint.startswith(("http://", "https://")):
            raise MnerysCliError(
                f"Invalid endpoint {endpoint!r}: must be http(s)://",
            )
        self.endpoint = endpoint.rstrip("/")
        self.token = token
        self._timeout = timeout
        # ``transport`` exists only so tests can point the same client at an
        # in-process ASGI/Mock transport; production uses real HTTP.
        self._client = httpx.Client(timeout=timeout, transport=transport)

    # ------------------------------------------------------------------
    # Low-level
    # ------------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    def _request(
        self, method: str, path: str, *, json_body=None, params=None,
        content: bytes | None = None, content_type: str | None = None, timeout: float | None = None,
        allow_not_found: bool = False,
    ) -> httpx.Response:
        headers = self._headers()
        options: dict[str, Any] = {"json": json_body, "params": params}
        if timeout is not None:
            options["timeout"] = timeout
        if content_type:
            headers["Content-Type"] = content_type
            options["content"] = content
        try:
            response = self._client.request(method, self.endpoint + path, headers=headers, **options)
        except httpx.TransportError as exc:
            raise MnerysCliError(f"Could not reach {self.endpoint}: {exc}") from exc
        if response.status_code in (401, 403):
            detail = _detail(response)
            raise AuthError(
                f"Gateway rejected the request ({response.status_code}). "
                f"{detail or 'The token is missing, invalid or not authorized.'}",
            )
        if response.status_code >= 400 and not (allow_not_found and response.status_code == 404):
            raise MnerysCliError(
                f"Gateway error {response.status_code}: {_detail(response)}",
            )
        return response

    def verify_connection(self) -> int:
        """Check exact v1 discovery, not a health page or provider inference."""
        try:
            return len(self.models())
        except AuthError:
            # Endpoint-controlled text is not appropriate for onboarding;
            # misconfigured proxies can echo request headers in error bodies.
            raise AuthError("Gateway rejected the supplied credential; profile unchanged") from None
        except MnerysCliError:
            raise MnerysCliError("Could not verify the Gateway v1 connection; profile unchanged") from None

    def health(self) -> tuple[int, str]:
        """Plain health check; returns (status_code, body prefix)."""
        try:
            response = self._client.get(self.endpoint + "/api/health", timeout=10)
            return response.status_code, response.text[:80]
        except httpx.TransportError as exc:
            return 0, str(exc)

    def reported_server_build(self) -> dict[str, str]:
        """Read the same optional provenance as Web, without a credential."""
        try:
            with self._client.stream(
                "GET", self.endpoint + "/api/version", timeout=5, follow_redirects=False,
                headers={"Accept": "application/json"},
            ) as response:
                if response.status_code != 200:
                    return {}
                raw = bytearray()
                for chunk in response.iter_bytes(chunk_size=1024):
                    raw.extend(chunk)
                    if len(raw) > _MAX_BUILD_BYTES:
                        return {}
            data = json.loads(raw)
        except (httpx.HTTPError, ValueError, RecursionError):
            return {}
        if not isinstance(data, dict):
            return {}
        reported = {}
        for key, pattern in (("version", _BUILD_VERSION), ("build", _BUILD_VERSION), ("source_commit", _BUILD_COMMIT)):
            value = data.get(key)
            if isinstance(value, str) and len(value) <= 64 and pattern.fullmatch(value):
                reported[key] = value.lower() if key == "source_commit" else value
        return reported

    # ------------------------------------------------------------------
    # Gateway API v1
    # ------------------------------------------------------------------

    def create_turn(
        self, session_id: str, message: str, *, mode: str = "chat",
        idempotency_key: str | None = None, attachment_ids: tuple[str, ...] = (),
        image_attachment_id: str | None = None,
    ) -> dict:
        body: dict[str, Any] = {
            "session_id": session_id, "message": message, "mode": mode,
        }
        if idempotency_key:
            body["idempotency_key"] = idempotency_key
        if attachment_ids:
            body["attachment_ids"] = list(attachment_ids)
        if image_attachment_id is not None:
            body["image_attachment_id"] = image_attachment_id
        response = self._request("POST", "/api/v1/turns", json_body=body)
        return response.json()

    def upload_text_attachment(self, format: str, body: bytes) -> str:
        mime = {"txt": "text/plain", "md": "text/markdown"}.get(format)
        if not mime:
            raise MnerysCliError("Only plain text and Markdown can be attached")
        return self._upload_attachment("text", format, mime, body)

    def require_image_input(self, session_id: str) -> None:
        response = self._request("GET", "/api/v1/sessions/" + quote(session_id, safe="") + "/image-input")
        try:
            payload = response.json()
            if (
                response.status_code != 200 or not isinstance(payload, dict)
                or payload.get("session_id") != session_id or payload.get("image_input") is not True
            ):
                raise ValueError
        except ValueError:
            raise MnerysCliError("Gateway did not confirm the session's image input") from None

    def upload_image_attachment(self, format: str, body: bytes) -> str:
        mime = {"png": "image/png", "jpg": "image/jpeg"}.get(format)
        if not mime:
            raise MnerysCliError("Only PNG and JPEG can be attached")
        return self._upload_attachment("image", format, mime, body)

    def _upload_attachment(self, kind: str, format: str, mime: str, body: bytes) -> str:
        response = self._request("POST", "/api/v1/attachments/" + kind,
                                 params={"format": format}, content=body, content_type=mime)
        try:
            data = response.json()
            identifier = data.get("attachment_id") if isinstance(data, dict) else None
            if (response.status_code != 201 or not isinstance(identifier, str)
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,255}", identifier)):
                raise ValueError
        except ValueError:
            raise MnerysCliError("Gateway did not confirm the attachment") from None
        return identifier

    def session_turns(self, session_id: str, *, limit: int) -> dict:
        response = self._request(
            "GET", "/api/v1/sessions/" + quote(session_id, safe="") + "/turns",
            params={"limit": limit},
        )
        return self._require_session_turns(response, session_id, limit)

    @staticmethod
    def _require_session_turns(response: httpx.Response, session_id: str, limit: int) -> dict:
        try:
            data = response.json()
            if response.status_code != 200 or not isinstance(data, dict) or data.get("session_id") != session_id:
                raise ValueError
            rows = data.get("turns")
            if not isinstance(rows, list) or len(rows) > limit:
                raise ValueError
            seen = set()
            items = []
            for row in rows:
                if not isinstance(row, dict):
                    raise ValueError
                identifier, status, created_at = row.get("turn_id"), row.get("status"), row.get("created_at")
                if (
                    not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", identifier)
                    or identifier in seen or not isinstance(status, str) or status not in _SAVED_TURN_STATES
                    or (created_at is not None and (not isinstance(created_at, str) or len(created_at) > 40))
                ):
                    raise ValueError
                seen.add(identifier)
                items.append({"turn_id": identifier, "status": status, "created_at": created_at})
        except ValueError:
            raise MnerysCliError("Gateway did not confirm the saved turn list") from None
        return {"session_id": session_id, "turns": items}

    def saved_turn_view(self, turn_id: str, *, timeout: float = 5, after_text: int | None = None) -> dict:
        response = self._request(
            "GET", "/api/v1/turns/" + quote(turn_id, safe="") + "/saved-view", timeout=timeout,
            params={"after_text": after_text} if after_text is not None else None,
        )
        return self._require_saved_turn_view(response, turn_id, after_text)

    @staticmethod
    def _require_saved_turn_view(
        response: httpx.Response, turn_id: str, after_text: int | None = None,
    ) -> dict:
        try:
            view = response.json()
            if (
                response.status_code != 200 or not isinstance(view, dict)
                or view.get("turn_id") != turn_id or type(view.get("status")) is not str
                or view["status"] not in _SAVED_TURN_STATES or "text" not in view
                or (view["text"] is not None and (view["status"] != "completed" or not isinstance(view["text"], str)))
            ):
                raise ValueError
            if after_text is not None and (
                type(view.get("next_after_text")) is not int
                or not after_text <= view["next_after_text"] <= 10_000_000
                or not isinstance(view.get("preview"), str) or len(view["preview"]) > 16384
                or (view["preview"] and (
                    view["status"] != "running" or view["next_after_text"] == after_text
                ))
            ):
                raise ValueError
        except ValueError:
            raise MnerysCliError("Gateway did not confirm the saved turn status") from None
        keys = ("turn_id", "status", "text")
        if after_text is not None:
            keys += ("preview", "next_after_text")
        return {key: view[key] for key in keys}

    def turn_snapshot(self, turn_id: str) -> dict:
        response = self._request("GET", f"/api/v1/turns/{quote(turn_id, safe='')}")
        try:
            snapshot = response.json()
            if response.status_code != 200 or not isinstance(snapshot, dict):
                raise ValueError
            session_id, status = snapshot.get("session_id"), snapshot.get("status")
            if (
                snapshot.get("turn_id") != turn_id or not isinstance(session_id, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id)
                or not isinstance(status, str) or status not in _TURN_SNAPSHOT_STATES
            ):
                raise ValueError
            terminal = snapshot.get("terminal")
            if terminal is not None:
                if not isinstance(terminal, str) or len(terminal) > 40 or "T" not in terminal:
                    raise ValueError
                datetime.fromisoformat(terminal)
        except (ValueError, RecursionError):
            raise MnerysCliError("Gateway did not confirm the turn status") from None
        return {key: snapshot[key] for key in ("turn_id", "session_id", "status", "terminal") if key in snapshot}

    def turn_events(self, turn_id: str, after_seq: int = 0) -> list[dict]:
        """Fetch and parse the sanitized SSE event stream."""
        response = self._request(
            "GET", f"/api/v1/turns/{turn_id}/events",
            params={"after_seq": after_seq},
        )
        items: list[dict] = []
        for line in response.text.splitlines():
            if not line.startswith("data: "):
                continue
            payload = line[6:]
            if payload == "[DONE]":
                break
            try:
                items.append(json.loads(payload))
            except ValueError:
                # The server serializes sanitized payloads; a malformed frame
                # is evidence of a contract violation and must not crash.
                continue
        return items

    def replay_turn_page(self, turn_id: str, *, after: int, limit: int) -> dict:
        path = "/api/v1/turns/" + quote(turn_id, safe="") + "/events"
        response = self._request("GET", path, params={"after_seq": after, "limit": limit})
        events, complete = [], False
        previous = after
        try:
            for line in response.text.splitlines():
                if line.startswith("event: error"):
                    raise ValueError
                if not line.startswith("data: "):
                    continue
                body = line[6:]
                if body == "[DONE]":
                    complete = True  # End of the page, not completion of the turn.
                    break
                event = json.loads(body)
                if (not isinstance(event, dict) or type(event.get("sequence")) is not int
                        or event["sequence"] <= previous or not isinstance(event.get("kind"), str)
                        or not isinstance(event.get("payload"), dict) or len(events) >= limit):
                    raise ValueError
                events.append(event)
                previous = event["sequence"]
            if not complete:
                raise ValueError
        except ValueError:
            raise MnerysCliError("Gateway could not confirm a complete page of turn events") from None
        return {"turn_id": turn_id, "after": after, "last_sequence": previous, "events": events}

    def cancel_turn(self, turn_id: str, session_id: str) -> dict:
        response = self._request(
            "POST", "/api/v1/turns/" + quote(turn_id, safe="") + "/cancel",
            json_body={"session_id": session_id},
        )
        try:
            data = response.json()
            if (response.status_code != 200 or not isinstance(data, dict)
                    or data.get("turn_id") != turn_id or data.get("status") != "cancelled"):
                raise ValueError
        except ValueError:
            raise MnerysCliError("Gateway did not confirm cancellation") from None
        return data

    @staticmethod
    def _search_body(query: str, limit: int, archived: bool) -> dict:
        body = {"q": query, "limit": limit}
        if archived:
            body["archived"] = True
        return body

    def search_sessions(self, query: str, *, limit: int, archived: bool = False) -> dict:
        response = self._request(
            "POST", "/api/v1/sessions/search", json_body=self._search_body(query, limit, archived),
        )
        return self._require_search_page(response, limit, archived)

    @staticmethod
    def _require_search_page(response: httpx.Response, limit: int, archived: bool) -> dict:
        try:
            payload = response.json()
            if response.status_code != 200 or not isinstance(payload, dict) or type(payload.get("partial")) is not bool:
                raise ValueError
            if archived and payload.get("archived") is not True:
                raise MnerysCliError("Gateway did not confirm archived conversation search")
            if not archived and payload.get("archived") is True:
                raise ValueError
            rows = payload.get("results")
            if not isinstance(rows, list) or len(rows) > limit:
                raise ValueError
            safe = []
            for row in rows:
                if not isinstance(row, dict) or row.get("role") not in ("user", "assistant"):
                    raise ValueError
                for key in ("session_id", "message_id"):
                    identifier = row.get(key)
                    if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", identifier):
                        raise ValueError
                name, snippet, stamp = row.get("session_name"), row.get("content_snippet"), row.get("timestamp")
                if (not isinstance(name, str) or len(name) > 200
                        or not isinstance(snippet, str) or not 1 <= len(snippet) <= 282
                        or (stamp is not None and (not isinstance(stamp, str) or len(stamp) > 40))):
                    raise ValueError
                safe.append({key: row[key] for key in (
                    "message_id", "session_id", "session_name", "role", "content_snippet", "timestamp",
                )})
            return {"results": safe, "partial": payload["partial"], **({"archived": True} if archived else {})}
        except (KeyError, ValueError):
            raise MnerysCliError("Gateway returned invalid conversation search results") from None

    def sessions(self, *, archived: bool = False) -> list[dict]:
        params = {"archived": "true"} if archived else None
        response = self._request("GET", "/api/v1/sessions", params=params)
        return self._require_session_list(response)

    @staticmethod
    def _require_session_list(response: httpx.Response) -> list[dict]:
        try:
            data = response.json()
            rows = data.get("sessions") if isinstance(data, dict) else None
            if response.status_code != 200 or not isinstance(rows, list):
                raise ValueError
            if any(
                not isinstance(row, dict) or not isinstance(row.get("id"), str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", row["id"])
                for row in rows
            ) or len({row["id"] for row in rows}) != len(rows):
                raise ValueError
        except ValueError:
            raise MnerysCliError("Gateway returned an invalid conversation list") from None
        return rows

    def session_history(self, session_id: str, *, limit: int = 50, offset: int = 0) -> dict:
        response = self._request(
            "GET", "/api/v1/sessions/" + quote(session_id, safe=""),
            params={"limit": limit, "offset": offset},
        )
        try:
            payload = response.json()
            if response.status_code != 200 or not isinstance(payload, dict):
                raise ValueError
            session, history = payload.get("session"), payload.get("history")
            if not isinstance(session, dict) or session.get("id") != session_id or not isinstance(history, list):
                raise ValueError
            if "archived" in session and type(session["archived"]) is not bool:
                raise ValueError
            if not all(type(payload.get(key)) is int and payload[key] >= 0 for key in ("offset", "limit", "total")):
                raise ValueError
            if not all(type(payload.get(key)) is bool for key in ("has_more_before", "has_more_after")):
                raise ValueError
            page_limit = max(1, min(limit, 500))
            page_offset = max(0, min(offset, payload["total"]))
            page_slots = min(page_limit, payload["total"] - page_offset)
            # The Gateway can omit hidden history rows without changing the
            # stored-row offsets. A visible page may therefore be shorter,
            # but it cannot contradict the requested page or stored bounds.
            if (
                payload["limit"] != page_limit or payload["offset"] != page_offset
                or payload["has_more_before"] != (page_offset > 0)
                or payload["has_more_after"] != (page_offset + page_limit < payload["total"])
                or len(history) > page_slots
                or any(not isinstance(row, dict) or not isinstance(row.get("role"), str)
                       or not isinstance(row.get("content"), str) for row in history)
            ):
                raise ValueError
        except (ValueError, RecursionError):
            raise MnerysCliError("Gateway returned an invalid conversation history") from None
        summary = {key: session.get(key) for key in ("id", "name", "model", "mode")}
        if "archived" in session:
            summary["archived"] = session["archived"]
        return {
            "session": summary,
            "history": [{"role": row["role"], "content": row["content"]} for row in history],
            **{key: payload[key] for key in ("offset", "limit", "total", "has_more_before", "has_more_after")},
        }

    def session_export(self, session_id: str) -> dict:
        path = "/api/v1/sessions/" + quote(session_id, safe="") + "/export"
        response = self._request("GET", path)
        try:
            if response.status_code != 200 or len(response.content) > 16 * 1024 * 1024:
                raise ValueError
            doc = response.json()
            keys = ("name", "model", "exported")
            if not isinstance(doc, dict) or not all(isinstance(doc.get(key), str) for key in keys):
                raise ValueError
            messages = doc.get("messages")
            if not isinstance(messages, list) or any(
                not isinstance(m, dict) or m.get("role") not in ("user", "assistant")
                or not isinstance(m.get("content"), str) for m in messages
            ):
                raise ValueError
        except (ValueError, RecursionError):
            raise MnerysCliError("Gateway did not confirm a saved transcript export") from None
        return {**{key: doc[key] for key in keys}, "messages": [
            {key: message[key] for key in ("role", "content")} for message in messages
        ]}

    @staticmethod
    def _is_reported_session_cwd(value: Any) -> bool:
        # This is metadata from the Gateway, not a local filesystem path.
        return isinstance(value, str) and bool(value.strip()) and not any(
            ord(char) < 32 for char in value
        )

    def session_settings(self, session_id: str) -> dict:
        path = "/api/v1/sessions/" + quote(session_id, safe="") + "/settings"
        result = self._require_session_settings(self._request("GET", path), session_id)
        if result.get("cwd") is not None and not self._is_reported_session_cwd(result["cwd"]):
            raise MnerysCliError("Gateway returned invalid conversation settings")
        return result

    def set_session_archived(self, session_id: str, *, archived: bool, expected_revision: int | None) -> dict:
        path = "/api/v1/sessions/" + quote(session_id, safe="") + "/archive"
        response = self._request("POST", path, json_body={
            "archived": archived, "expected_revision": expected_revision,
        })
        return self._require_archive_receipt(response, session_id, archived, expected_revision)

    @staticmethod
    def _require_archive_receipt(
        response: httpx.Response, session_id: str, archived: bool, expected_revision: int | None,
    ) -> dict:
        try:
            result = response.json()
            if (response.status_code != 200 or not isinstance(result, dict)
                    or result.get("id") != session_id or result.get("archived") is not archived):
                raise ValueError
            revision = result["revision"]
            if revision is not None and (type(revision) is not int or revision < 0):
                raise ValueError
            if expected_revision is not None and revision not in (expected_revision, expected_revision + 1):
                raise ValueError
        except (KeyError, ValueError):
            raise MnerysCliError("Gateway did not confirm the requested archive state") from None
        return {"id": session_id, "archived": archived, "revision": revision}

    def edit_session(self, session_id: str, **patch) -> dict:
        path = "/api/v1/sessions/" + quote(session_id, safe="")
        result = self._require_session_settings(self._request("PATCH", path, json_body=patch), session_id)
        revision = patch.get("expected_revision")
        # Exact fields whose canonical values do not depend on the Gateway
        # model registry or its filesystem. Model aliases and nonempty CWDs
        # are resolved by the Gateway, not compared to raw CLI arguments.
        confirmed = {key: patch[key].strip() for key in ("name", "endpoint_id") if key in patch}
        if "reasoning_effort" in patch:
            confirmed["reasoning_effort"] = patch["reasoning_effort"].strip().lower() or None
        if patch.get("cwd") == "":
            confirmed["cwd"] = None
        reported_cwd = result.get("cwd")
        if (
            (revision is not None and result.get("revision") != revision + 1)
            or any(key not in result or result[key] != value for key, value in confirmed.items())
            or ((patch.get("cwd") or reported_cwd is not None)
                and not self._is_reported_session_cwd(reported_cwd))
        ):
            raise MnerysCliError(
                "Gateway did not confirm the conversation edit. Check its settings before retrying."
            )
        return result

    @staticmethod
    def _require_session_settings(response: httpx.Response, session_id: str) -> dict:
        try:
            body = response.json()
            if response.status_code != 200 or not isinstance(body, dict) or body.get("id") != session_id:
                raise ValueError
            revision = body.get("revision")
            if revision is not None and (type(revision) is not int or revision < 0):
                raise ValueError
            if "archived" in body and type(body["archived"]) is not bool:
                raise ValueError
        except ValueError:
            raise MnerysCliError("Gateway returned invalid conversation settings") from None
        keys = (
            "id", "name", "model", "endpoint_id", "mode", "cwd", "reasoning_effort", "revision",
            "yolo_enabled", "archived",
        )
        return {key: body[key] for key in keys if key in body}

    def create_session(
        self, *, name: str = "", endpoint_id: str | None = None,
        model: str | None = None, cwd: str | None = None,
    ) -> dict:
        """Create one owner-scoped session (server-validated endpoint/model)."""
        body: dict[str, Any] = {"name": name}
        if endpoint_id:
            body["endpoint_id"] = endpoint_id
        if model:
            body["model"] = model
        if cwd is not None:
            body["cwd"] = cwd
        unconfirmed = "Gateway did not confirm creation. Check 'mnerys sessions list' before retrying."
        try:
            response = self._request("POST", "/api/v1/sessions", json_body=body)
        except MnerysCliError as exc:
            if isinstance(exc.__cause__, httpx.TransportError):
                raise MnerysCliError(unconfirmed) from None
            raise
        try:
            data = response.json()
            identifier = data.get("id") if isinstance(data, dict) else None
            if (
                response.status_code != 201 or not isinstance(identifier, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", identifier)
                or data.get("session_id") != identifier
                or ((cwd is not None or data.get("cwd") is not None)
                    and not self._is_reported_session_cwd(data.get("cwd")))
            ):
                raise ValueError
            fields = ("id", "session_id", "name", "model", "mode", "cwd")
            if any(key in data and not isinstance(data[key], (str, type(None))) for key in fields):
                raise ValueError
            return {key: data[key] for key in fields if key in data}
        except ValueError:
            raise MnerysCliError(unconfirmed) from None

    @staticmethod
    def _model_limits_path(session_id: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", session_id):
            raise MnerysCliError("Invalid conversation ID")
        return f"/api/v1/sessions/{session_id}/limits"

    @staticmethod
    def _require_model_limits(response: httpx.Response, session_id: str) -> dict:
        try:
            body = response.json()
            if response.status_code != 200 or not isinstance(body, dict) or body.get("session_id") != session_id:
                raise ValueError
            if any(key in body and not isinstance(body[key], (str, type(None))) for key in ("model", "endpoint_id")):
                raise ValueError
            revision = body.get("revision")
            if revision is not None and (type(revision) is not int or revision < 0):
                raise ValueError
        except ValueError:
            raise MnerysCliError("Gateway did not confirm limits for the exact conversation") from None

        result = {key: body[key] for key in ("session_id", "model", "endpoint_id", "revision") if key in body}
        for key in ("context_length", "max_output_tokens", "max_tokens_override", "effective_output_tokens"):
            number = body.get(key)
            result[key] = number if type(number) is int and number > 0 else None
        for value_key, source_key in (("context_length", "context_source"), ("max_output_tokens", "max_output_source")):
            source = body.get(source_key)
            result[source_key] = source if result[value_key] is not None and source in (
                "provider", "models_dev", "built_in", "override",
            ) else "unknown"
        return result

    def model_limits(self, session_id: str) -> dict:
        """Provider/model limits for one admitted Gateway session."""
        response = self._request("GET", self._model_limits_path(session_id))
        return self._require_model_limits(response, session_id)

    def session_approvals(self, session_id: str) -> list[dict]:
        path = "/api/v1/sessions/" + quote(session_id, safe="") + "/approvals"
        response = self._request("GET", path)
        try:
            payload = response.json()
            rows = payload.get("approvals") if isinstance(payload, dict) else None
            if response.status_code != 200 or not isinstance(rows, list) or len(rows) > 50:
                raise ValueError
        except (ValueError, RecursionError):
            raise MnerysCliError("Gateway returned invalid approval history") from None
        fields = ("approval_id", "turn_id", "tool_name", "status", "decision", "created_at", "expires_at", "consumed_at")
        return [{name: row.get(name) for name in fields}
                for row in rows if isinstance(row, dict) and isinstance(row.get("approval_id"), str)]

    def approval_preview(self, session_id: str, approval_id: str) -> dict:
        path = "/api/v1/approvals/" + quote(approval_id, safe="")
        response = self._request(
            "GET", path, params={"session_id": session_id, "summary": "true"}, allow_not_found=True,
        )
        if response.status_code == 404:
            # Pending previews are ephemeral; durable history can confirm a
            # terminal state but must never stand in for a pending preview.
            matches = [row for row in self.session_approvals(session_id) if row["approval_id"] == approval_id]
            if len(matches) != 1:
                raise MnerysCliError("No current preview or matching terminal approval in this history")
            row = matches[0]
            status, tool_name, turn_id = row["status"], row["tool_name"], row["turn_id"]
            if (
                not isinstance(status, str) or status not in _TERMINAL_APPROVAL_STATES
                or not isinstance(turn_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", turn_id)
            ):
                raise MnerysCliError("No current preview or matching terminal approval in this history")
            return {
                "approval_id": approval_id, "session_id": session_id, "status": status,
                "tool_name": tool_name if isinstance(tool_name, str) else None,
                "effects": [], "decision_channel": None,
            }
        try:
            body = response.json()
            if (response.status_code != 200 or not isinstance(body, dict)
                    or body.get("approval_id") != approval_id or body.get("session_id") != session_id):
                raise ValueError
            action = body.get("action")
            if not isinstance(action, dict):
                raise ValueError
        except ValueError:
            raise MnerysCliError("Gateway returned an invalid approval preview") from None
        effects = action.get("effects")
        return {
            "approval_id": approval_id, "session_id": session_id, "status": "pending",
            "tool_name": action.get("tool") if isinstance(action.get("tool"), str) else None,
            "effects": [effect for effect in effects if isinstance(effect, str)] if isinstance(effects, list) else [],
            "decision_channel": "interactive_owner",
        }

    def onboarding(self) -> dict:
        return self._onboarding_response(self._request("GET", "/api/v1/onboarding"))

    def update_onboarding(
        self, action: str, revision: int, *, before: dict, step: str | None = None,
    ) -> dict:
        body: dict[str, Any] = {"action": action, "revision": revision}
        if step is not None:
            body["step"] = step
        result = self._onboarding_response(self._request("PATCH", "/api/v1/onboarding", json_body=body))

        # Check the owner's exact reviewed snapshot, not merely the PATCH's
        # HTTP status. The Gateway owns the transition; never repeat it.
        steps = before["steps"]
        reviewed = set(before["reviewed"])
        status = before["status"]
        expected_status = {
            "resume": "completed" if status == "completed" else "in_progress",
            "skip": "completed" if status == "completed" else "skipped",
            "review": "in_progress",
            "restart": "in_progress",
            "finish": "completed",
        }.get(action)
        if action == "restart":
            reviewed.clear()
        elif action == "review":
            reviewed.add(step)
        expected_revision = revision + int(expected_status != status or reviewed != set(before["reviewed"]))
        if (
            revision != before["revision"] or expected_status is None
            or (action == "review" and (status != "in_progress" or step not in steps))
            or (action == "finish" and (status != "in_progress" or reviewed != set(steps)))
            or result["status"] != expected_status or result["steps"] != steps
            or set(result["reviewed"]) != reviewed or result["revision"] != expected_revision
        ):
            raise MnerysCliError(
                "Gateway did not confirm the requested checklist change. Check its status before retrying."
            )
        return result

    @staticmethod
    def _onboarding_response(response: httpx.Response) -> dict:
        try:
            body = response.json()
            if response.status_code != 200 or not isinstance(body, dict):
                raise ValueError
            status, steps, reviewed, revision = (body.get(key) for key in ("status", "steps", "reviewed", "revision"))
            if (
                status not in ("not_started", "in_progress", "skipped", "completed")
                or type(revision) is not int or not 0 <= revision < (1 << 53)
                or not isinstance(steps, list) or not steps or not isinstance(reviewed, list)
                or any(not isinstance(step, str) for step in steps)
                or any(not isinstance(step, str) or step not in steps for step in reviewed)
                or len(steps) != len(set(steps)) or len(reviewed) != len(set(reviewed))
            ):
                raise ValueError
        except ValueError:
            raise MnerysCliError("Gateway returned an invalid onboarding status") from None
        return {"status": status, "steps": steps, "reviewed": reviewed, "revision": revision}

    def workflow_view(
        self, view: str, *, workflow_id: str | None = None, limit: int = 50,
        status_filter: str | None = None,
    ) -> dict:
        paths = {"list": ("/api/v1/workflows", "workflows"),
                 "notifications": ("/api/v1/workflows/notifications", "notifications")}
        if view == "runs" and workflow_id:
            path, key = "/api/v1/workflows/" + quote(workflow_id, safe="") + "/runs", "runs"
        elif view in paths and workflow_id is None:
            path, key = paths[view]
        else:
            raise ValueError("Invalid workflow view")
        params = {"limit": limit}
        if status_filter is not None:
            if key != "workflows" or status_filter not in ("active", "paused"):
                raise ValueError("Invalid workflow schedule filter")
            params["status"] = status_filter
        response = self._request("GET", path, params=params)
        result = self._require_workflow_view(response, key, limit, workflow_id, status_filter)
        rows = result[key]
        if len(rows) > limit:
            raise MnerysCliError("Gateway returned an invalid workflow view")
        # A persisted row has one printable, distinct identity. Do not
        # silently deduplicate an ambiguous page or return a partial result.
        seen: set[str] = set()
        for row in rows:
            identifier = row["id"]
            if (not isinstance(identifier, str) or not identifier or not identifier.isprintable()
                    or identifier != identifier.strip() or identifier in seen):
                raise MnerysCliError("Gateway returned an invalid workflow view")
            seen.add(identifier)
        return result

    @staticmethod
    def _require_workflow_view(
        response: httpx.Response, key: str, limit: int, workflow_id: str | None = None,
        status_filter: str | None = None,
    ) -> dict:
        try:
            payload = response.json()
            rows = payload.get(key) if isinstance(payload, dict) else None
            if response.status_code != 200 or not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise ValueError
            if status_filter is not None and (
                payload.get("status_filter") != status_filter
                or len(rows) > limit or any(row.get("status") != status_filter for row in rows)
            ):
                raise ValueError
            if type(payload.get("has_more")) is not bool:
                raise ValueError
            if key == "notifications" and (
                len(rows) > limit or any(
                    not isinstance(row.get("id"), str) or not row["id"]
                    or any(row.get(name) is not None and not isinstance(row[name], str)
                           for name in ("workflow_id", "name", "status", "timestamp"))
                    for row in rows
                )
            ):
                raise ValueError
            if key == "runs" and "workflow_id" in payload and payload["workflow_id"] != workflow_id:
                raise ValueError
            if key == "runs" and any(
                "stop_requested" in row and (
                    row["stop_requested"] is not True or row.get("status") not in ("queued", "running")
                ) for row in rows
            ):
                raise ValueError
            if key == "runs":
                for row in rows:
                    if "worker_lease_expired" in row and (
                        row["worker_lease_expired"] is not True or row.get("status") not in ("queued", "running")
                        or "stop_requested" in row
                    ):
                        raise ValueError
                    if "worker_outcome_unconfirmed" in row and (
                        row["worker_outcome_unconfirmed"] is not True or row.get("status") != "aborted"
                    ):
                        raise ValueError
                    if "queued_at" not in row:
                        continue  # Older Gateway summaries have no separate queue time.
                    stamp = row["queued_at"]
                    if (row.get("status") != "queued" or row.get("started_at") is not None
                            or not isinstance(stamp, str)
                            or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z", stamp)):
                        raise ValueError
                    datetime.fromisoformat(stamp)
            schedule = None
            if key == "runs" and "schedule_state" in payload:
                # Older servers may omit this summary. A supplied status
                # must belong to the exact confirmed workflow.
                state = payload["schedule_state"]
                if payload.get("workflow_id") != workflow_id or not isinstance(state, dict):
                    raise ValueError
                status, stamp = state["status"], state["next_run"]
                if status not in (None, "active", "paused", "completed"):
                    raise ValueError
                if stamp is not None:
                    if (status != "active" or not isinstance(stamp, str)
                            or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z", stamp)):
                        raise ValueError
                    datetime.fromisoformat(stamp)
                schedule = {"status": status, "next_run": stamp}
        except (KeyError, ValueError):
            raise MnerysCliError("Gateway returned an invalid workflow view") from None
        columns = {
            "workflows": ("id", "name", "status", "schedule", "trigger_type", "next_run", "last_run"),
            "runs": ("id", "status", "started_at", "finished_at"),
            "notifications": ("id", "workflow_id", "name", "status", "timestamp"),
        }[key]
        result = {key: [{name: row.get(name) for name in columns} for row in rows],
                  "has_more": payload["has_more"]}
        if key == "runs":
            for summary, row in zip(result[key], rows):
                if "queued_at" in row:
                    summary["queued_at"] = row["queued_at"]
                if row.get("stop_requested") is True:
                    summary["stop_requested"] = True
                if row.get("worker_lease_expired") is True:
                    summary["worker_lease_expired"] = True
                if row.get("worker_outcome_unconfirmed") is True:
                    summary["worker_outcome_unconfirmed"] = True
        if key == "runs" and "workflow_id" in payload:
            result["workflow_id"] = payload["workflow_id"]
        if schedule is not None:
            result["schedule_state"] = schedule
        if status_filter is not None:
            result["status_filter"] = status_filter
        return result

    def list_reminders(self) -> dict:
        response = self._request("GET", "/api/v1/workflows/reminders", params={"include_paused": "true"})
        result = self._json_reminder(response)
        items = result.get("reminders")
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise MnerysCliError("Gateway returned an invalid reminder list")
        return {"reminders": [self._reminder_summary(item) for item in items],
                "has_more": result.get("has_more") is True}

    def add_reminder(self, *, key: str, name: str, message: str, scheduled_at: str) -> dict:
        payload = {"key": key, "name": name, "message": message, "scheduled_at": scheduled_at}
        return self._reminder_summary(self._json_reminder(self._request(
            "POST", "/api/v1/workflows/reminders", json_body=payload,
        )))

    def pause_reminder(self, identifier: str, *, expected_revision: int) -> dict:
        path = "/api/v1/workflows/reminders/" + quote(identifier, safe="") + "/pause"
        result = self._reminder_summary(self._json_reminder(self._request(
            "PATCH", path, json_body={"expected_revision": expected_revision},
        )))
        if (result["id"] != identifier or result["status"] != "paused"
                or result.get("revision") != expected_revision + 1):
            raise MnerysCliError("Gateway did not confirm the requested reminder pause")
        return result

    def reschedule_reminder(
        self, identifier: str, *, scheduled_at: str, expected_revision: int, resume: bool = False,
    ) -> dict:
        path = "/api/v1/workflows/reminders/" + quote(identifier, safe="")
        if resume:
            path += "/resume"
        result = self._reminder_summary(self._json_reminder(self._request(
            "PATCH", path, json_body={"scheduled_at": scheduled_at, "expected_revision": expected_revision},
        )))
        try:
            asked = datetime.fromisoformat(scheduled_at.replace("Z", "+00:00"))
            confirmed = datetime.fromisoformat(result["scheduled_at"].replace("Z", "+00:00"))
            if (result["id"] != identifier or asked.tzinfo is None or confirmed.tzinfo is None
                    or asked != confirmed or result.get("revision") not in (expected_revision, expected_revision + 1)
                    or result["status"] not in ("active", "completed", "cancelled", "expired", "denied")
                    or (resume and result.get("revision") != expected_revision + 1)):
                raise ValueError
        except ValueError:
            raise MnerysCliError("Gateway did not confirm the requested reminder time") from None
        return result

    def cancel_reminder(self, identifier: str, *, expected_revision: int | None = None) -> dict:
        path = "/api/v1/workflows/reminders/" + quote(identifier, safe="") + "/cancel"
        if expected_revision is None:
            response = self._request("POST", path)
        else:
            response = self._request("PATCH", path, json_body={"expected_revision": expected_revision})
        result = self._reminder_summary(self._json_reminder(response))
        if (result["id"] != identifier or result["status"] != "cancelled"
                or (expected_revision is not None and result.get("revision") != expected_revision)):
            raise MnerysCliError("Gateway did not confirm the requested reminder cancellation")
        return result

    @staticmethod
    def _json_reminder(response: httpx.Response) -> dict:
        try:
            result = response.json()
            if response.status_code not in (200, 201) or not isinstance(result, dict):
                raise ValueError
        except ValueError:
            raise MnerysCliError("Gateway returned an invalid reminder response") from None
        return result

    @staticmethod
    def _reminder_summary(result: dict) -> dict:
        keys = ("id", "name", "scheduled_at", "status", "destination", "delivery")
        if (not all(isinstance(result.get(key), str) for key in keys)
                or result["destination"] != "web" or result["delivery"] != "in_app_only"):
            raise MnerysCliError("Gateway did not confirm a private Web reminder")
        summary = {key: result[key] for key in keys}
        if "revision" in result:
            revision = result["revision"]
            if type(revision) is not int or not 0 <= revision < (1 << 53):
                raise MnerysCliError("Gateway returned an invalid reminder revision")
            summary["revision"] = revision
        if "receipt_recorded_at" in result:
            stamp = result["receipt_recorded_at"]
            try:
                if result["status"] != "completed" or not isinstance(stamp, str):
                    raise ValueError
                receipt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                if receipt.tzinfo is None:
                    raise ValueError
            except ValueError:
                raise MnerysCliError("Gateway returned an invalid in-app receipt time") from None
            summary["receipt_recorded_at"] = stamp
        return summary

    @staticmethod
    def _require_reasoning_preference(response: httpx.Response, *, requested: str | None = None) -> dict:
        try:
            result = response.json()
        except ValueError:
            raise MnerysCliError("Gateway returned an invalid reasoning preference") from None
        effort = result.get("effort") if isinstance(result, dict) else None
        if not isinstance(effort, str) or effort not in _ACCOUNT_REASONING_LEVELS:
            raise MnerysCliError("Gateway returned an invalid reasoning preference")
        if requested is not None:
            normalized = requested.strip().lower()
            if effort != _ACCOUNT_REASONING_ALIASES.get(normalized, normalized):
                raise MnerysCliError("Gateway did not confirm the requested reasoning preference")
        return result

    def reasoning(self) -> dict:
        """Read the account-global Chat/Utility/Research reasoning preference."""
        return self._require_reasoning_preference(self._request("GET", "/api/v1/reasoning"))

    def set_reasoning(self, effort: str) -> dict:
        """Change the same authenticated Gateway setting used by Web/TUI."""
        response = self._request("PUT", "/api/v1/reasoning", json_body={"effort": effort})
        return self._require_reasoning_preference(response, requested=effort)

    def provider_observations(self) -> dict:
        """Read this account's recent observations, never a shared pool."""
        response = self._request("GET", "/api/v1/provider-accounts")
        try:
            body = response.json()
            if (response.status_code != 200 or not isinstance(body, dict)
                    or body.get("scope") != "account_observations"):
                raise ValueError
            rows = body.get("accounts")
            if not isinstance(rows, list) or len(rows) > 2048:
                raise ValueError
            result = []
            for row in rows:
                if not isinstance(row, dict):
                    raise ValueError
                identifier = row.get("account_fingerprint")
                status = row.get("state")
                cooldown = row.get("cooldown_seconds_remaining")
                if (not isinstance(identifier, str) or not re.fullmatch(r"[0-9a-f]{8}", identifier)
                        or status not in ("healthy", "degraded", "cooling_down", "unavailable", "disabled", "unknown")
                        or type(cooldown) is not int or not 0 <= cooldown <= 86400):
                    raise ValueError
                result.append({"account_fingerprint": identifier, "state": status,
                               "cooldown_seconds_remaining": cooldown})
        except ValueError:
            raise MnerysCliError("Gateway did not confirm private provider observations") from None
        return {"scope": "account_observations", "accounts": result}

    @staticmethod
    def _require_model_catalog(response: httpx.Response) -> list[dict]:
        try:
            payload = response.json()
            models = payload.get("models") if isinstance(payload, dict) else None
            if response.status_code != 200 or not isinstance(models, list) or any(
                not isinstance(item, dict) or not isinstance(item.get("id"), str)
                or not item["id"].strip() for item in models
            ):
                raise ValueError
        except ValueError:
            raise MnerysCliError("Gateway did not confirm a valid model catalog") from None
        return models

    def models(self) -> list[dict]:
        rows = self._require_model_catalog(self._request("GET", "/api/v1/models"))
        # Project only the public v1 inventory, never arbitrary model metadata
        # from the remote response (particularly for machine-readable output).
        seen: set[tuple[str, str | None]] = set()
        result: list[dict] = []
        for row in rows:
            model_id, endpoint, host = row["id"], row.get("endpoint_id"), row.get("host")
            if (
                not model_id.isprintable() or model_id != model_id.strip()
                or ("endpoint_id" in row and (
                    not isinstance(endpoint, str) or not endpoint.isprintable()
                    or endpoint != endpoint.strip()
                ))
                or ("host" in row and (
                    not isinstance(host, str) or (host and (
                        not host.isprintable() or any(c.isspace() or c in "/@?#\\" for c in host)
                    ))
                ))
            ):
                raise MnerysCliError("Gateway did not confirm a valid model catalog")
            route = (model_id, endpoint)
            if route in seen:
                raise MnerysCliError("Gateway did not confirm a valid model catalog: duplicate route")
            seen.add(route)
            model = {key: row[key] for key in ("id", "host", "endpoint_id") if key in row}
            if type(row.get("image_input_cached")) is bool:
                model["image_input_cached"] = row["image_input_cached"]
            result.append(model)
        return result

    @staticmethod
    def _require_advertised_inventory(response: httpx.Response, category: str) -> list:
        def is_label(value):
            return isinstance(value, str) and bool(value) and value.isprintable() and value == value.strip()

        def is_unique_labels(values):
            return (isinstance(values, list) and all(is_label(value) for value in values)
                    and len(set(values)) == len(values))

        try:
            payload = response.json()
            values = payload.get(category) if isinstance(payload, dict) else None
            if response.status_code != 200 or not isinstance(values, list):
                raise ValueError
            if category == "tools":
                if not is_unique_labels(values):
                    raise ValueError
                return values
            result = []
            seen = set()
            for value in values:
                if not isinstance(value, dict) or not is_label(value.get("id")):
                    raise ValueError
                identifier = value["id"]
                if identifier in seen:
                    raise ValueError
                seen.add(identifier)
                summary = {"id": identifier}
                if "modes" in value:
                    modes = value["modes"]
                    if not is_unique_labels(modes):
                        raise ValueError
                    summary["modes"] = modes
                result.append(summary)
            return result
        except ValueError:
            raise MnerysCliError(f"Gateway did not confirm advertised {category}") from None

    def agents(self) -> list[dict]:
        return self._require_advertised_inventory(self._request("GET", "/api/v1/agents"), "agents")

    def tools(self) -> list[str]:
        return self._require_advertised_inventory(self._request("GET", "/api/v1/tools"), "tools")

    # ------------------------------------------------------------------

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> Self:
        """Context-manager support: ``with GatewayClient(...) as client``."""
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


def _detail(response: httpx.Response) -> str:
    try:
        data = response.json()
        if isinstance(data, dict) and data.get("detail"):
            return str(data["detail"])[:200]
    except ValueError:
        pass
    return response.text[:200]