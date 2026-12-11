"""平台层：CORS、认证方式、配置校验。"""
import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.main import app


def test_cors_preflight_is_allowed(client):
    resp = client.options("/api/v1/children", headers={
        "Origin": "http://localhost:3000",
        "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "authorization",
    })
    assert resp.status_code == 200
    assert resp.headers.get("access-control-allow-origin") == "http://localhost:3000"


def test_cors_simple_request_puts_header(client):
    resp = client.get("/health", headers={"Origin": "http://localhost:3000"})
    assert resp.status_code == 200
    assert resp.headers.get("access-control-allow-origin") == "http://localhost:3000"


def test_unknown_origin_is_not_allowed(client):
    resp = client.options("/api/v1/children", headers={
        "Origin": "http://evil.example",
        "Access-Control-Request-Method": "GET",
    })
    assert resp.headers.get("access-control-allow-origin") is None


def test_openapi_uses_http_bearer_so_swagger_accepts_raw_token():
    schemes = app.openapi()["components"]["securitySchemes"]
    assert "OAuth2PasswordBearer" not in schemes
    assert any(s["type"] == "http" and s["scheme"] == "bearer" for s in schemes.values())


def test_health(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


def _settings_kwargs(secret):
    return {"database_url": "postgresql+psycopg://u:p@localhost:5432/db", "jwt_secret": secret}


def test_short_jwt_secret_is_rejected_at_startup():
    with pytest.raises(ValidationError):
        Settings(**_settings_kwargs("x"))


def test_placeholder_jwt_secret_is_rejected_at_startup():
    with pytest.raises(ValidationError):
        Settings(**_settings_kwargs("replace_with_at_least_32_random_bytes"))


def test_long_random_jwt_secret_is_accepted():
    settings = Settings(**_settings_kwargs("A" * 48))
    assert settings.jwt_secret == "A" * 48
