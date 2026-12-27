import hashlib
import json

import httpx
from fastapi.testclient import TestClient

from replication_service.main import create_app

H = {"X-Internal-Token": "t"}
DATA = b"payload"


class FakeCluster:
    def __init__(self):
        self.up = ["storage-0", "storage-1", "storage-2"]
        self.objects = {"storage-0": {1: DATA}, "storage-1": {1: DATA}, "storage-2": {}}
        self.locations = ["storage-0", "storage-1"]

    def chunk(self):
        return {"chunk_id": 1, "size": len(DATA), "hash": hashlib.sha256(DATA).hexdigest(),
                "nodes": list(self.locations)}

    def __call__(self, request):
        host, path = request.url.host, request.url.path
        if host == "registry":
            nodes = [{"id": n, "base_url": f"http://{n}", "used_bytes": 0} for n in self.up]
            return httpx.Response(200, json={"data": {"nodes": nodes}})
        if host == "metadata":
            if request.method == "PUT":
                self.locations = sorted(json.loads(request.content)["node_ids"])
                return httpx.Response(200, json={"data": {}})
            data = self.chunk() if path.endswith("replicas") else {"chunks": [self.chunk()]}
            return httpx.Response(200, json={"data": data})
        store = self.objects[host]
        chunk_id = int(path.rsplit("/", 1)[1])
        if request.method == "PUT":
            store[chunk_id] = request.content
        elif request.method == "DELETE":
            store.pop(chunk_id, None)
        elif chunk_id not in store:
            return httpx.Response(404)
        return httpx.Response(200, content=store.get(chunk_id, b""))


def build():
    cluster = FakeCluster()
    app = create_app("sqlite://", "t", httpx.Client(transport=httpx.MockTransport(cluster)),
                     run_background=False)
    return app, cluster


def test_plan_picks_distinct_healthy_nodes():
    app, _ = build()
    with TestClient(app) as client:
        reply = client.post("/replication/plan", json={"chunk_id": 21, "size": 1048576}, headers=H)
        targets = reply.json()["data"]["target_nodes"]
        assert len(set(targets)) == 2
        assert client.post("/replication/plan", json={"chunk_id": 1, "size": 1}).status_code == 401


def test_node_down_restores_replication_factor():
    app, cluster = build()
    cluster.up.remove("storage-1")
    with TestClient(app) as client:
        client.post("/replication/node-down", json={"node_id": "storage-1"}, headers=H)
        assert cluster.locations == ["storage-0", "storage-2"]
        assert cluster.objects["storage-2"][1] == DATA
        tasks = client.get("/replication/tasks", headers=H).json()["data"]["tasks"]
        assert [(t["status"], t["target_node"]) for t in tasks] == [("DONE", "storage-2")]


def test_failed_task_is_retried():
    app, cluster = build()
    cluster.up.remove("storage-1")
    good = cluster.objects["storage-0"].pop(1)  # source temporarily unreadable
    with TestClient(app) as client:
        app.state.repair()
        task = client.get("/replication/tasks", headers=H).json()["data"]["tasks"][0]
        assert task["status"] == "PENDING" and task["attempts"] == 1
        cluster.objects["storage-0"][1] = good
        app.state.repair()
        task = client.get("/replication/tasks", headers=H).json()["data"]["tasks"][0]
        assert task["status"] == "DONE" and task["attempts"] == 2


def test_excess_replica_is_trimmed():
    app, cluster = build()
    cluster.locations = ["storage-0", "storage-1", "storage-2"]
    cluster.objects["storage-2"][1] = DATA
    app.state.repair()
    assert len(cluster.locations) == 2
    assert sum(1 in s for s in cluster.objects.values()) == 2


def test_integrity_check_replaces_corrupt_replica():
    app, cluster = build()
    cluster.objects["storage-1"][1] = b"bit rot"
    with TestClient(app) as client:
        reply = client.post("/integrity/check", headers=H).json()["data"]
        assert reply["bad_replicas"] == [{"chunk_id": 1, "node_id": "storage-1"}]
    good = [n for n in cluster.locations if cluster.objects[n].get(1) == DATA]
    assert len(good) == 2
