import os

import httpx
import pytest
from fastapi.testclient import TestClient

from metadata_service.main import create_app

H = {"X-Internal-Token": "t"}
USER = {"Authorization": "Bearer user1"}
OTHER = {"Authorization": "Bearer user2"}


class FakeCluster:
    """Stands in for Auth, Node Registry, Replication and the storage nodes."""

    def __init__(self):
        self.objects = {"storage-0": {}, "storage-1": {}, "storage-2": {}}
        self.broken: set[str] = set()

    def __call__(self, request: httpx.Request):
        host, path = request.url.host, request.url.path
        if host == "auth":
            uid = int(request.headers["Authorization"][-1])
            return httpx.Response(200, json={"data": {"user_id": uid, "role": "user"}})
        if host == "registry":
            nodes = [{"id": n, "base_url": f"http://{n}"} for n in self.objects]
            return httpx.Response(200, json={"data": {"nodes": nodes}})
        if host == "replication":
            import json
            body = json.loads(request.content)
            targets = [n for n in self.objects if n not in body["exclude"]][: body["count"]]
            return httpx.Response(200, json={"data": {"target_nodes": targets}})
        if host in self.broken:
            return httpx.Response(500)
        chunk_id = int(path.rsplit("/", 1)[1])
        if request.method == "PUT":
            self.objects[host][chunk_id] = request.content
            return httpx.Response(201)
        if request.method == "DELETE":
            self.objects[host].pop(chunk_id, None)
            return httpx.Response(200)
        if chunk_id in self.objects[host]:
            return httpx.Response(200, content=self.objects[host][chunk_id])
        return httpx.Response(404)


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setenv("CHUNK_SIZE_BYTES", "1024")
    cluster = FakeCluster()
    app = create_app("sqlite://", "t", httpx.Client(transport=httpx.MockTransport(cluster)))
    with TestClient(app) as client:
        yield client, cluster


def upload(client, data):
    return client.post("/files", files={"file": ("a.bin", data)}, headers=USER)


def test_upload_chunks_and_download(setup):
    client, cluster = setup
    data = os.urandom(2500)
    reply = upload(client, data)
    assert reply.status_code == 201
    assert reply.json()["data"] == {"file_id": 1, "chunks": 3, "replication_factor": 2,
                                    "status": "AVAILABLE"}
    assert sum(len(v) for v in cluster.objects.values()) == 6  # 3 chunks x 2 replicas
    assert client.get("/files/1/download", headers=USER).content == data


def test_download_survives_one_bad_replica(setup):
    client, cluster = setup
    data = os.urandom(100)
    upload(client, data)
    cluster.objects["storage-0"] = {k: b"corrupt" for k in cluster.objects["storage-0"]}
    assert client.get("/files/1/download", headers=USER).content == data


def test_failed_node_is_replaced_during_upload(setup):
    client, cluster = setup
    cluster.broken.add("storage-0")
    assert upload(client, b"x" * 10).json()["data"]["status"] == "AVAILABLE"
    nodes = client.get("/files/1", headers=USER).json()["data"]["chunk_list"][0]["nodes"]
    assert nodes == ["storage-1", "storage-2"]


def test_upload_fails_cleanly_without_storage(setup):
    client, cluster = setup
    cluster.broken.update(cluster.objects)
    reply = upload(client, b"x")
    assert reply.status_code == 503 and reply.json()["error"]["code"] == "NO_STORAGE_AVAILABLE"
    assert client.get("/files", headers=USER).json()["data"]["files"] == []


def test_ownership_and_delete(setup):
    client, cluster = setup
    upload(client, b"secret")
    assert client.get("/files/1", headers=OTHER).status_code == 404
    assert client.delete("/files/1", headers=OTHER).status_code == 404
    assert client.get("/files").status_code == 401
    assert client.delete("/files/1", headers=USER).status_code == 200
    assert all(not v for v in cluster.objects.values())


def test_replica_endpoints(setup):
    client, _ = setup
    upload(client, b"abc")
    assert client.get("/chunks/1/replicas").status_code == 401
    put = client.put("/chunks/1/replicas", json={"node_ids": ["storage-2", "storage-1"]}, headers=H)
    assert put.json()["data"]["nodes"] == ["storage-1", "storage-2"]
    assert client.get("/chunks/1/replicas", headers=H).json()["data"]["nodes"] == ["storage-1", "storage-2"]
