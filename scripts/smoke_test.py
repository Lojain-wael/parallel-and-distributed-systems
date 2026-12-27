#!/usr/bin/env python3
"""Smoke test: readiness, 3 storage nodes UP, then one upload/download/delete round trip."""
import os
import sys
import time
import uuid

import httpx

AUTH = os.getenv("AUTH_URL", "http://localhost:8001")
META = os.getenv("METADATA_URL", "http://localhost:8002")
REGISTRY = os.getenv("REGISTRY_URL", "http://localhost:8003")


def wait(check, what, timeout=90):
    end = time.time() + timeout
    while time.time() < end:
        try:
            if check():
                return
        except (httpx.HTTPError, KeyError, ValueError):
            pass
        time.sleep(2)
    sys.exit(f"SMOKE TEST FAILED: {what}")


def main():
    for url in (AUTH, META, REGISTRY):
        wait(lambda url=url: httpx.get(f"{url}/ready").status_code == 200, f"{url}/ready")
    wait(lambda: len(httpx.get(f"{REGISTRY}/nodes?status=UP").json()["data"]["nodes"]) == 3,
         "3 storage nodes UP")
    creds = {"name": "smoke", "email": f"smoke-{uuid.uuid4().hex[:8]}@test.com", "password": "Strong123"}
    token = httpx.post(f"{AUTH}/auth/register", json=creds).raise_for_status().json()["data"]["token"]
    headers = {"Authorization": f"Bearer {token}"}
    data = os.urandom(1_500_000)
    with httpx.Client(base_url=META, headers=headers, timeout=60) as client:
        up = client.post("/files", files={"file": ("smoke.bin", data)}).raise_for_status().json()["data"]
        got = client.get(f"/files/{up['file_id']}/download").raise_for_status().content
        if got != data:
            sys.exit("SMOKE TEST FAILED: downloaded bytes differ")
        client.delete(f"/files/{up['file_id']}").raise_for_status()
    print("SMOKE TEST PASSED", up)


if __name__ == "__main__":
    main()
