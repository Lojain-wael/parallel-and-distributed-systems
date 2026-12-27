import hashlib

import httpx
import pytest
from fastapi.testclient import TestClient

from storage_service.main import create_app

H = {"X-Internal-Token": "t"}
DATA = b"hello chunk"


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(str(tmp_path), "t", run_background=False)) as c:
        yield c


def test_put_get_delete(client):
    digest = hashlib.sha256(DATA).hexdigest()
    put = client.put("/objects/1", content=DATA, headers={**H, "X-Chunk-Hash": digest})
    assert put.status_code == 201 and put.json()["data"]["hash"] == digest
    got = client.get("/objects/1", headers=H)
    assert got.content == DATA and got.headers["X-Chunk-Hash"] == digest
    assert "storage_used_bytes 11.0" in client.get("/metrics").text
    assert client.delete("/objects/1", headers=H).status_code == 200
    assert client.get("/objects/1", headers=H).status_code == 404


def test_hash_mismatch_and_auth(client):
    bad = client.put("/objects/1", content=DATA, headers={**H, "X-Chunk-Hash": "0" * 64})
    assert bad.json()["error"]["code"] == "HASH_MISMATCH"
    assert client.put("/objects/1", content=DATA).status_code == 401
    assert client.post("/chaos/latency", json={"latency_ms": 1}).status_code == 401


def test_chaos_hits_objects_but_not_probes(client):
    client.post("/chaos/error-rate", json={"error_rate": 1}, headers=H)
    assert client.get("/objects/1", headers=H).json()["error"]["code"] == "CHAOS_ERROR"
    assert client.get("/health").status_code == 200
    assert client.get("/ready").status_code == 200
    client.delete("/chaos", headers=H)
    assert client.get("/objects/1", headers=H).status_code == 404


def test_chaos_latency(client):
    client.post("/chaos/latency", json={"latency_ms": 200}, headers=H)
    assert client.get("/objects/1", headers=H).elapsed.total_seconds() >= 0.2


def test_registers_then_heartbeats(tmp_path):
    seen = []

    def registry(request):
        seen.append(request.url.path)
        return httpx.Response(200, json={})

    app = create_app(str(tmp_path), "t", httpx.Client(transport=httpx.MockTransport(registry)),
                     run_background=False, node_name="storage-1")
    app.state.heartbeat()
    app.state.heartbeat()
    assert seen == ["/nodes/register", "/nodes/storage-1/heartbeat", "/nodes/storage-1/heartbeat"]
