import pytest
from fastapi.testclient import TestClient

from auth_service.main import create_app

USER = {"name": "Ali", "email": "a@mail.com", "password": "Strong123"}


@pytest.fixture
def client():
    with TestClient(create_app("sqlite://", "test-secret-that-is-at-least-32-bytes")) as c:
        yield c


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def test_register_login_verify(client):
    reply = client.post("/auth/register", json=USER)
    assert reply.status_code == 201
    body = reply.json()
    assert body["success"] and body["meta"]["service"] == "auth-service" and body["meta"]["request_id"]
    token = client.post("/auth/login", json=USER).json()["data"]["token"]
    verified = client.get("/auth/verify", headers=bearer(token)).json()["data"]
    assert verified == {"user_id": 1, "email": "a@mail.com", "role": "user"}


def test_duplicate_email_and_wrong_password(client):
    client.post("/auth/register", json=USER)
    assert client.post("/auth/register", json=USER).json()["error"]["code"] == "EMAIL_TAKEN"
    bad = client.post("/auth/login", json={**USER, "password": "nope"})
    assert bad.status_code == 401 and bad.json()["success"] is False


def test_validation_error_uses_standard_format(client):
    reply = client.post("/auth/register", json={"name": "x", "email": "bad", "password": "1"})
    assert reply.status_code == 422
    assert reply.json()["error"]["code"] == "VALIDATION_ERROR"


def test_refresh_token_works_only_once(client):
    refresh = client.post("/auth/register", json=USER).json()["data"]["refresh_token"]
    assert client.post("/auth/refresh", json={"refresh_token": refresh}).status_code == 200
    assert client.post("/auth/refresh", json={"refresh_token": refresh}).status_code == 401


def test_bad_token_rejected(client):
    assert client.get("/auth/verify", headers=bearer("garbage")).status_code == 401
    assert client.get("/auth/verify").status_code == 401


def test_probes_and_metrics(client):
    assert client.get("/health").status_code == 200
    assert client.get("/ready").status_code == 200
    assert "http_requests_total" in client.get("/metrics").text
