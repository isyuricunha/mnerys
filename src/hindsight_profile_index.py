"""Narrow Hindsight memory-bank transport for opted-in profile indexing.

This is not an authorization service or a user-provided endpoint. The server
must bind a verified tenant credential and the profile instance's opaque bank
before constructing a client. Local records remain the source of prompt text.
"""

from __future__ import annotations

from enum import StrEnum
import ipaddress
import json
import re
from time import monotonic
from typing import Collection
from urllib.parse import urlsplit
from uuid import UUID

import httpx


_MAX_RESPONSE_BYTES = 128 * 1024
_IO_SECONDS = 8
_BANK_ID = re.compile(r"[0-9a-f]{32}")
_CONTEXT_PREFIX = "mnerys-profile-entry:"


class HindsightIndexError(RuntimeError):
    """The requested state was not confirmed; don't log response content."""


class HindsightRetainState(StrEnum):
    """A provider report, not proof of indexing, absence, or erased data."""

    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    NOT_FOUND = "not_found"


def _endpoint_origin(origin: str) -> str:
    try:
        parts = urlsplit(origin)
        parts.port  # Validate its syntax and range even when not supplied.
        host = parts.hostname
        if not host or parts.username is not None or parts.password is not None:
            raise ValueError
        if parts.scheme not in {"http", "https"} or parts.path not in {"", "/"} or parts.query or parts.fragment:
            raise ValueError
        if any(char.isspace() or char in "\\?#" for char in origin):
            raise ValueError
        if parts.scheme == "http" and not ipaddress.ip_address(host).is_loopback:
            raise ValueError
    except ValueError:
        raise ValueError("Hindsight needs a fixed HTTPS origin (HTTP only for loopback tests)") from None
    return origin.rstrip("/")


def _canonical_id(value: str, name: str) -> str:
    try:
        parsed = str(UUID(value))
        if parsed == value:
            return parsed
    except (AttributeError, TypeError, ValueError):
        pass
    raise ValueError(f"Invalid private profile {name} identifier")


def _memory_id(value: str) -> str:
    return _canonical_id(value, "memory")


def _retain_item(memory_id: str, content: str) -> dict[str, str]:
    document_id = _memory_id(memory_id)
    if not isinstance(content, str) or not 1 <= len(content) <= 5000 or not content.strip():
        raise ValueError("Invalid private profile memory text")
    return {"content": content, "document_id": document_id, "context": _CONTEXT_PREFIX + document_id}


class HindsightProfileIndex:
    def __init__(
        self, origin: str, tenant_token: str, profile_bank_id: str, *,
        transport: httpx.BaseTransport | None = None,
    ):
        origin = _endpoint_origin(origin)
        if not isinstance(tenant_token, str) or not re.fullmatch(r"[!-~]{1,4096}", tenant_token):
            raise ValueError("Hindsight requires a dedicated tenant credential")
        if not isinstance(profile_bank_id, str) or not _BANK_ID.fullmatch(profile_bank_id):
            raise ValueError("Invalid private profile bank identifier")
        self._bank = "mnerys-" + profile_bank_id
        self._path = origin + "/v1/default/banks/" + self._bank
        self._client = httpx.Client(
            headers={"Authorization": "Bearer " + tenant_token, "Accept": "application/json",
                     "Accept-Encoding": "identity"},
            timeout=httpx.Timeout(_IO_SECONDS, connect=2), follow_redirects=False, trust_env=False,
            transport=transport,
        )

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self) -> None:
        self._client.close()

    def _request(
        self, method: str, path: str, payload: dict | None = None, *, params: dict[str, str] | None = None,
    ) -> dict:
        deadline = monotonic() + _IO_SECONDS
        try:
            with self._client.stream(method, self._path + path, json=payload, params=params) as response:
                if response.status_code != 200:
                    # A redirect, 404, 429 or uncertain acknowledgement is
                    # not confirmation and must not cause an implicit retry.
                    raise HindsightIndexError(f"Hindsight did not confirm the operation (HTTP {response.status_code})")
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise HindsightIndexError("Hindsight returned an unsupported content encoding")
                body = bytearray()
                for chunk in response.iter_bytes():
                    if monotonic() >= deadline:
                        raise HindsightIndexError("Hindsight request could not be confirmed within the time limit")
                    if len(body) + len(chunk) > _MAX_RESPONSE_BYTES:
                        raise HindsightIndexError("Hindsight returned a response over the configured limit")
                    body.extend(chunk)
                try:
                    result = json.loads(body)
                except (ValueError, RecursionError):
                    raise HindsightIndexError("Hindsight returned an invalid response") from None
        except httpx.HTTPError:
            # Do not include URL, underlying request, provider bodies or data.
            raise HindsightIndexError("Hindsight request could not be confirmed") from None
        if not isinstance(result, dict):
            raise HindsightIndexError("Hindsight returned an invalid response")
        return result

    def _retain_confirmed(self, result: dict, *, async_: bool) -> bool:
        return (
            result.get("success") is True and result.get("async") is async_
            and result.get("bank_id") == self._bank and type(result.get("items_count")) is int
            and result["items_count"] == 1
        )

    def retain(self, memory_id: str, content: str) -> None:
        result = self._request("POST", "/memories", {
            "async": False, "items": [_retain_item(memory_id, content)],
        })
        if not self._retain_confirmed(result, async_=False):
            raise HindsightIndexError("Hindsight did not confirm this memory write")

    def queue_retain(self, memory_id: str, content: str, *, operation_id: str) -> None:
        """Request one async retain; acknowledgement only, without a retry.

        The caller must already have durable consent and recorded the ID
        before any request. Only use with a verified compatible backend.
        """
        operation_id = _canonical_id(operation_id, "operation")
        result = self._request("POST", "/memories", {
            "async": True, "items": [_retain_item(memory_id, content)], "operation_id": operation_id,
        })
        if (
            not self._retain_confirmed(result, async_=True)
            or result.get("operation_id") != operation_id
            or result.get("operation_ids") not in (None, [], [operation_id])
        ):
            raise HindsightIndexError("Hindsight did not confirm this retain operation")

    def retain_status(self, operation_id: str) -> HindsightRetainState:
        """Read only the bound operation's status; never ask for its raw payload."""
        operation_id = _canonical_id(operation_id, "operation")
        result = self._request(
            "GET", "/operations/" + operation_id, params={"include_payload": "false"},
        )
        failure = HindsightIndexError("Hindsight did not confirm this retain operation status")
        if (
            result.get("operation_id") != operation_id or result.get("id") not in (None, operation_id)
            or result.get("bank_id") not in (None, self._bank)
            or result.get("task_payload") is not None
        ):
            raise failure
        try:
            status = HindsightRetainState(result.get("status"))
        except ValueError:
            raise failure from None
        types = [result[field] for field in ("operation_type", "task_type") if result.get(field) is not None]
        if any(kind != "retain" for kind in types) or (status != HindsightRetainState.NOT_FOUND and not types):
            raise failure
        return status

    def ranked_ids(self, query: str, active_ids: Collection[str]) -> tuple[str, ...]:
        """Return only IDs still in the local consented bank; never remote prose."""
        if not isinstance(query, str):
            raise ValueError("Invalid memory recall query")
        query = query.strip()[:5000]
        allowed = {_memory_id(value) for value in active_ids}
        if not query or not allowed:
            return ()
        result = self._request("POST", "/memories/recall", {
            "query": query, "budget": "low", "max_tokens": 1024,
            "types": ["world", "experience"], "prefer_observations": False,
        })
        rows = result.get("results")
        if not isinstance(rows, list):
            raise HindsightIndexError("Hindsight did not return a memory result list")
        selected = []
        for row in rows:
            if not isinstance(row, dict) or row.get("type") not in ("world", "experience"):
                continue
            label = row.get("context")
            if not isinstance(label, str) or not label.startswith(_CONTEXT_PREFIX):
                continue
            memory_id = label[len(_CONTEXT_PREFIX):]
            if memory_id in allowed and memory_id not in selected:
                selected.append(memory_id)
            if len(selected) == 4:
                break
        return tuple(selected)

    def forget(self, memory_id: str) -> None:
        document_id = _memory_id(memory_id)
        result = self._request("DELETE", "/documents/" + document_id)
        if result.get("success") is not True or result.get("document_id") != document_id:
            raise HindsightIndexError("Hindsight did not confirm this document deletion")
