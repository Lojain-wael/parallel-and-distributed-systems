import time

import httpx
from fastapi.testclient import TestClient

from registry_service.main import create_app

H = {"X-Internal-Token": "t"}


def test_register_heartbeat_and_down_detection(monkeypatch):
    monkeypatch.setenv("HEARTBEAT_TIMEOUT_SECONDS", "0.5")
    notified = []

    def replication(request):
        notified.append(request.url.path)
        return httpx.Response(202, json={})

    app = create_app("sqlite://", "t", httpx.Client(transport=httpx.MockTransport(replication)),
                     run_background=False)
    with TestClient(app) as client:
        for n in ("storage-0", "storage-1"):
            client.post("/nodes/register", json={"name": n, "base_url": f"http://{n}:8000"}, headers=H)
        time.sleep(0.6)
        client.post("/nodes/storage-0/heartbeat", json={"used_bytes": 5}, headers=H)
        app.state.detect_failures()
        app.state.detect_failures()  # must not notify twice

        up = client.get("/nodes", params={"status": "UP"}).json()["data"]["nodes"]
        assert [n["id"] for n in up] == ["storage-0"] and up[0]["used_bytes"] == 5
        assert notified == ["/replication/node-down"]

        client.post("/nodes/storage-1/heartbeat", headers=H)
        assert len(client.get("/nodes?status=UP").json()["data"]["nodes"]) == 2


def test_unknown_node_and_auth():
    with TestClient(create_app("sqlite://", "t", run_background=False)) as client:
        assert client.post("/nodes/ghost/heartbeat", headers=H).status_code == 404
        body = {"name": "x", "base_url": "http://x"}
        assert client.post("/nodes/register", json=body).status_code == 401
