"""Native HTTP contract tests; no operational service, tokens or private data."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import httpx
import pytest

from src.hindsight_profile_index import HindsightIndexError, HindsightProfileIndex


BANK_ID = "a" * 32
OTHER_BANK = "b" * 32
ONE = "11111111-1111-4111-8111-111111111111"
TWO = "22222222-2222-4222-8222-222222222222"


def test_profile_retain_recall_and_forget_over_loopback_http():
    documents = {}
    seen = []

    class NativeFixture(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def dispatch(self):
            auth = self.headers.get("Authorization")
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"]))) if self.headers.get("Content-Length") else None
            _, _, _, _, bank, *path = self.path.split("/")
            seen.append((auth, bank, self.command, path, body))
            key = (auth, bank)
            bank_docs = documents.setdefault(key, {})
            if self.command == "DELETE":
                removed = bank_docs.pop(path[-1], None)
                result = {"success": removed is not None, "document_id": path[-1], "memory_units_deleted": 1}
            elif path == ["memories", "recall"]:
                result = {"results": [
                    {"context": item["context"], "text": "Never use remote prose", "type": "world"}
                    for item in bank_docs.values()
                ] + [
                    {"context": "mnerys-profile-entry:" + TWO, "text": "Out-of-scope", "type": "world"},
                    {"context": "mnerys-profile-entry:" + ONE, "text": "Synthesized", "type": "observation"},
                ]}
            else:
                item, = body["items"]
                assert body["async"] is False
                bank_docs[item["document_id"]] = item
                result = {"success": True, "bank_id": bank, "items_count": 1, "async": False}
            response = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

        do_POST = do_DELETE = dispatch

    server = ThreadingHTTPServer(("127.0.0.1", 0), NativeFixture)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f"http://127.0.0.1:{server.server_port}"
    try:
        with HindsightProfileIndex(origin, "synthetic-alice", BANK_ID) as alice, (
            HindsightProfileIndex(origin, "synthetic-bob", BANK_ID)
        ) as bob, HindsightProfileIndex(origin, "synthetic-alice", OTHER_BANK) as second:
            alice.retain(ONE, "A synthetic private memory.")
            assert alice.ranked_ids("memory", [ONE]) == (ONE,)
            assert bob.ranked_ids("memory", [ONE]) == ()
            assert second.ranked_ids("memory", [ONE]) == ()
            alice.forget(ONE)
            assert alice.ranked_ids("memory", [ONE]) == ()
            with pytest.raises(HindsightIndexError, match="document deletion"):
                alice.forget(ONE)
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
    assert seen[0][0:4] == ("Bearer synthetic-alice", "mnerys-" + BANK_ID, "POST", ["memories"])
    assert seen[1][-1]["types"] == ["world", "experience"]
    assert seen[1][-1]["prefer_observations"] is False
    assert "synthetic private memory" not in repr(seen[1])


@pytest.mark.parametrize("origin", [
    "http://example.invalid", "https://alice:fake@example.invalid", "https://example.invalid/route",
    "https://example.invalid?token=test", "https://example.invalid#fragment", "file:///tmp",
])
def test_profile_index_requires_a_fixed_origin(origin):
    with pytest.raises(ValueError, match="fixed HTTPS origin"):
        HindsightProfileIndex(origin, "synthetic", BANK_ID)


@pytest.mark.parametrize("status,body", [
    (302, b"Sensitive redirect"), (404, b"Sensitive not found"), (429, b"Sensitive provider detail"),
    (200, b"Sensitive malformed JSON"), (200, b'{"results":"wrong shape"}'),
    (200, b"X" * (128 * 1024 + 1)),
])
def test_index_does_not_retry_expose_raw_error_or_treat_failure_as_confirmation(status, body):
    calls = []

    def reply(request):
        calls.append(request)
        return httpx.Response(status, content=body, headers={"Location": "https://unrelated.example/unsafe"})

    with HindsightProfileIndex(
        "https://hindsight.example", "synthetic", BANK_ID, transport=httpx.MockTransport(reply),
    ) as index:
        assert index.ranked_ids("no bank data", []) == ()
        with pytest.raises(ValueError, match="identifier"):
            index.forget("../documents")
        with pytest.raises(HindsightIndexError) as failure:
            index.ranked_ids("query", [ONE])
    assert len(calls) == 1
    assert "Sensitive" not in str(failure.value)
    assert "unrelated.example" not in str(failure.value)
