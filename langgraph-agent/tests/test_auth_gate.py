"""The hosted service must be an account gate and nothing else.

These tests pin the two guarantees that make "all local" real:

  * accounts can be verified/approved/disabled here, and
  * no tool, chat, or backend route exists on this service.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from lgraph_agent.auth_gate import create_app

ADMIN_EMAIL = "admin@wireup.local"
ADMIN_PASSWORD = "adminpass123"


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("AGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_ACCOUNTS_FILE", str(tmp_path / "accounts.json"))
    monkeypatch.setenv("AGENT_ADMIN_EMAIL", ADMIN_EMAIL)
    monkeypatch.setenv("AGENT_ADMIN_PASSWORD", ADMIN_PASSWORD)
    monkeypatch.setenv("AGENT_ADMIN_SECRET", "test-secret-that-is-long-enough-123456")
    monkeypatch.setenv("AGENT_COOKIE_SAMESITE", "lax")
    monkeypatch.setenv("AGENT_COOKIE_SECURE", "false")
    return TestClient(create_app())


def _login(client: TestClient, email: str = ADMIN_EMAIL, password: str = ADMIN_PASSWORD):
    return client.post("/api/login", json={"email": email, "password": password})


def test_health_reports_auth_only_service(client: TestClient):
    health = client.get("/health")
    assert health.status_code == 200
    body = health.json()
    assert body["service"] == "auth-gate"
    assert body["auth"] == "email_password"
    assert body["remote_auth_url"] is None
    assert body["tools"] == 0
    assert body["mcp"]["connected"] is False


def test_there_are_no_tool_or_chat_routes(client: TestClient):
    """The hosted box must be incapable of executing tools."""
    for path in ("/api/chat", "/api/tools", "/api/session", "/api/mcp/reconnect"):
        assert client.post(path, json={}).status_code == 404, path


def test_login_issues_cookie_that_me_accepts(client: TestClient):
    assert _login(client, password="wrong-password").status_code == 401

    response = _login(client)
    assert response.status_code == 200
    assert response.json()["user"]["email"] == ADMIN_EMAIL
    assert response.json()["user"]["admin"] is True

    cookie = response.cookies.get("wireup_agent_session")
    assert cookie

    # The local agent replays the cookie as a raw header on /api/me.
    me = client.get("/api/me", cookies={"wireup_agent_session": cookie})
    assert me.status_code == 200
    assert me.json()["email"] == ADMIN_EMAIL


def test_admin_can_approve_and_disable_accounts(client: TestClient):
    assert _login(client).status_code == 200

    added = client.post(
        "/api/admin/users",
        json={"email": "user@example.com", "password": "userpass123", "name": "User"},
    )
    assert added.status_code == 200
    account_id = added.json()["user"]["id"]
    assert added.json()["user"]["active"] is True

    assert _login(client, "user@example.com", "userpass123").status_code == 200

    # Sign back in as the administrator to disable the account.
    assert _login(client).status_code == 200
    disabled = client.patch(f"/api/admin/users/{account_id}", json={"active": False})
    assert disabled.status_code == 200
    assert disabled.json()["user"]["active"] is False

    assert _login(client, "user@example.com", "userpass123").status_code == 401


def test_anonymous_admin_access_is_rejected(client: TestClient):
    assert client.get("/api/admin/users").status_code == 401
