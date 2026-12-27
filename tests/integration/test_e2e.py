"""End-to-end test against a running system (docker compose, local processes or Kubernetes).

Environment:
  AUTH_URL, METADATA_URL, REGISTRY_URL   base URLs (defaults match docker compose)
  STOP_NODE_CMD / START_NODE_CMD         shell commands that stop and start storage-2;
                                         the failure test is skipped when unset
"""
import hashlib
import os
import subprocess
import time
import uuid

import httpx
import pytest

AUTH = os.getenv("AUTH_URL", "http://localhost:8001")
META = os.getenv("METADATA_URL", "http://localhost:8002")
REGISTRY = os.getenv("REGISTRY_URL", "http://localhost:8003")
PAYLOAD = os.urandom(3 * 1024 * 1024 + 123)


def wait_for(check, timeout=90, what="condition"):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            result = check()
            if result:
                return result
        except (httpx.HTTPError, KeyError):
            pass
        time.sleep(1)
    pytest.fail(f"timed out waiting for {what}")


def up_nodes():
    reply = httpx.get(f"{REGISTRY}/nodes", params={"status": "UP"})
    return sorted(n["id"] for n in reply.json()["data"]["nodes"])


@pytest.fixture(scope="module")
def session():
    for url in (AUTH, META, REGISTRY):
        wait_for(lambda url=url: httpx.get(f"{url}/ready").status_code == 200, what=f"{url} ready")
    wait_for(lambda: len(up_nodes()) == 3, what="3 storage nodes")
    creds = {"name": "E2E", "email": f"e2e-{uuid.uuid4().hex[:8]}@test.com", "password": "Strong123"}
    token = httpx.post(f"{AUTH}/auth/register", json=creds).json()["data"]["token"]
    with httpx.Client(base_url=META, headers={"Authorization": f"Bearer {token}"}, timeout=60) as c:
        yield c


@pytest.fixture(scope="module")
def file_id(session):
    reply = session.post("/files", files={"file": ("big.bin", PAYLOAD)})
    assert reply.status_code == 201, reply.text
    data = reply.json()["data"]
    assert data["chunks"] == 4 and data["status"] == "AVAILABLE"
    yield data["file_id"]
    session.delete(f"/files/{data['file_id']}")


def chunk_nodes(session, file_id):
    return [c["nodes"] for c in session.get(f"/files/{file_id}").json()["data"]["chunk_list"]]


def assert_download(session, file_id):
    got = session.get(f"/files/{file_id}/download")
    assert got.status_code == 200, got.text
    assert hashlib.sha256(got.content).digest() == hashlib.sha256(PAYLOAD).digest()


def test_upload_replicates_and_downloads(session, file_id):
    placements = chunk_nodes(session, file_id)
    assert all(len(set(nodes)) == 2 for nodes in placements), placements
    assert_download(session, file_id)


@pytest.mark.skipif(not os.getenv("STOP_NODE_CMD"), reason="STOP_NODE_CMD not set")
def test_node_failure_is_repaired(session, file_id):
    subprocess.run(os.environ["STOP_NODE_CMD"], shell=True, check=True)
    try:
        wait_for(lambda: "storage-2" not in up_nodes(), what="storage-2 DOWN")
        assert_download(session, file_id)  # surviving replicas serve reads
        wait_for(
            lambda: all(len(n) == 2 and "storage-2" not in n for n in chunk_nodes(session, file_id)),
            what="re-replication")
        assert_download(session, file_id)
    finally:
        subprocess.run(os.environ["START_NODE_CMD"], shell=True, check=True)
    wait_for(lambda: len(up_nodes()) == 3, what="storage-2 back")
