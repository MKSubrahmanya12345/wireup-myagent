import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.wireup.core.auth import get_jwt_secret


def test_live_api_stack_rejects_oversized_post_body():
    with TestClient(create_app()) as client:
        response = client.post(
            '/api/projects',
            content='x' * 600001,
            headers={'Content-Type': 'application/json'},
        )
        assert response.status_code == 413
        assert response.headers['x-content-type-options'] == 'nosniff'


def test_production_mode_without_access_token_fails_closed(monkeypatch):
    monkeypatch.setenv('WIREUP_DEPLOYMENT', 'production')
    monkeypatch.setenv('JWT_SECRET_KEY', 'j' * 48)
    monkeypatch.delenv('WIREUP_ACCESS_TOKEN', raising=False)
    with pytest.raises(ValueError, match='WIREUP_ACCESS_TOKEN'):
        with TestClient(create_app()):
            pass


def test_production_jwt_secret_rejects_missing_or_default_values_and_derives_safe_fallback(monkeypatch):
    monkeypatch.setenv('WIREUP_DEPLOYMENT', 'production')
    monkeypatch.delenv('JWT_SECRET_KEY', raising=False)
    monkeypatch.delenv('WIREUP_ACCESS_TOKEN', raising=False)
    with pytest.raises(RuntimeError, match='JWT_SECRET_KEY'):
        get_jwt_secret()

    # With a valid 32+ char WIREUP_ACCESS_TOKEN present on Render, derives a
    # domain-separated 64-hex HMAC signing secret so /api/auth/login stays up.
    monkeypatch.setenv('WIREUP_ACCESS_TOKEN', 'a' * 40)
    derived = get_jwt_secret()
    assert isinstance(derived, str) and len(derived) == 64

    monkeypatch.setenv('JWT_SECRET_KEY', 'wireup-secret-key-change-in-production-min-32-chars')
    with pytest.raises(RuntimeError, match='placeholder'):
        get_jwt_secret()

    monkeypatch.setenv('JWT_SECRET_KEY', 'short-secret')
    with pytest.raises(RuntimeError, match='32 characters'):
        get_jwt_secret()


def test_production_mcp_http_accepts_dedicated_mcp_token_and_access_token(monkeypatch):
    monkeypatch.setenv('WIREUP_DEPLOYMENT', 'production')
    monkeypatch.setenv('WIREUP_ACCESS_TOKEN', 'a' * 40)
    monkeypatch.setenv('WIREUP_MCP_TOKEN', 'm' * 40)
    monkeypatch.setenv('JWT_SECRET_KEY', 's' * 48)
    with TestClient(create_app()) as client:
        unauth = client.post('/api/mcp/http', json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
        assert unauth.status_code == 401

        for valid_token in ('m' * 40, 'a' * 40):
            authed = client.post(
                '/api/mcp/http',
                json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'},
                headers={'Authorization': f'Bearer {valid_token}'},
            )
            assert authed.status_code == 200
            tools = {item['name'] for item in authed.json()['result']['tools']}
            assert len(tools) >= 50
            assert {'status', 'select_project', 'compile_firmware', 'read_project'} <= tools


def test_production_hosted_app_public_read_vs_protected_mutations(monkeypatch):
    monkeypatch.setenv('WIREUP_DEPLOYMENT', 'production')
    monkeypatch.setenv('WIREUP_ACCESS_TOKEN', 'a' * 40)
    monkeypatch.setenv('JWT_SECRET_KEY', 's' * 48)
    with TestClient(create_app()) as client:
        # Unauthenticated public read passes SecurityMiddleware (404 because slug does not exist yet, NOT 401)
        public_get = client.get('/api/hosted-apps/demo-weather-station')
        assert public_get.status_code == 404

        # Listing, publishing, and deleting hosted apps still require Bearer authentication
        assert client.get('/api/hosted-apps').status_code == 401
        assert client.post('/api/hosted-apps', json={'project_id': 'abc'}).status_code == 401
        assert client.delete('/api/hosted-apps/demo-weather-station').status_code == 401

