"""T-01 foundation tests: config, CSRF, health, error handling, R-48 client IP."""

from __future__ import annotations

import base64
from dataclasses import replace

import httpx
import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.config import ConfigError, get_settings, load_settings, normalize_sqlalchemy_url
from app.deps import extract_client_ip, get_client_ip, is_lan_ip, strip_ip_port
from app.errors import AppError, ErrorCode
from app.main import app, create_app


def _valid_env() -> dict[str, str]:
    return {
        "APP_ENV": "dev",
        "DATABASE_URL": "postgresql://127.0.0.1/wanlong_test",
        "PHONE_HMAC_KEY": "test-hmac-key",
        "DATA_ENC_KEY": base64.b64encode(b"0" * 32).decode("ascii"),
        "PIN_PEPPER": "test-pin-pepper",
        "COOKIE_SECURE": "false",
        "LAN_CIDRS": "127.0.0.0/8,10.0.0.0/8,192.168.0.0/16",
        "UPLOAD_DIR": "./data/uploads",
        "HLS_DIR": "./data/hls",
        "IMAGE_DIR": "./data/images",
        "FFMPEG_DIR": "/usr/bin",
        "MIN_FREE_GB": "15",
    }


def test_health_ok() -> None:
    with TestClient(app) as client:
        resp = client.get("/api/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["db"] == "ok"
    assert isinstance(body["version"], str) and len(body["version"]) > 0


def test_health_returns_503_when_db_unreachable() -> None:
    broken_settings = replace(
        get_settings(),
        database_url="postgresql://127.0.0.1:1/unreachable_db?connect_timeout=1",
    )
    broken_app = create_app(broken_settings)
    with TestClient(broken_app) as client:
        resp = client.get("/api/health")
    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "error"
    assert body["db"] == "error"


def test_not_found_returns_standard_error_format() -> None:
    with TestClient(app) as client:
        resp = client.get("/api/no-such")
    assert resp.status_code == 404
    body = resp.json()
    assert body["error"]["code"] == "NOT_FOUND"
    assert isinstance(body["error"]["message"], str) and body["error"]["message"]
    assert body["error"]["details"] == {}


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_unsafe_methods_without_csrf_header_return_403(method: str) -> None:
    with TestClient(app) as client:
        resp = client.request(method, "/api/health")
    assert resp.status_code == 403
    body = resp.json()
    assert body["error"]["code"] == "CSRF_REJECTED"


def test_post_with_wrong_csrf_header_returns_403() -> None:
    with TestClient(app) as client:
        resp = client.post("/api/health", headers={"X-Requested-With": "XMLHttpRequest"})
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "CSRF_REJECTED"


class _EchoPayload(BaseModel):
    count: int


def test_post_with_valid_csrf_header_passes_middleware() -> None:
    test_app = create_app(get_settings())

    @test_app.post("/api/_test/echo")
    def echo(payload: _EchoPayload) -> dict[str, int]:
        return {"count": payload.count}

    with TestClient(test_app) as client:
        ok_resp = client.post(
            "/api/_test/echo",
            json={"count": 3},
            headers={"X-Requested-With": "wanlong"},
        )
        assert ok_resp.status_code == 200
        assert ok_resp.json() == {"count": 3}

        bad_resp = client.post(
            "/api/_test/echo",
            json={"count": "not-an-int"},
            headers={"X-Requested-With": "wanlong"},
        )
        assert bad_resp.status_code == 400
        err = bad_resp.json()["error"]
        assert err["code"] == "VALIDATION_FAILED"
        assert err["details"]["fields"][0]["field"] == "count"


def test_unhandled_exception_returns_500_without_traceback() -> None:
    test_app = create_app(get_settings())

    @test_app.get("/api/_test/boom")
    def boom() -> None:
        raise RuntimeError("sensitive internal detail")

    with TestClient(test_app, raise_server_exceptions=False) as client:
        resp = client.get("/api/_test/boom")
    assert resp.status_code == 500
    assert resp.json()["error"]["code"] == "INTERNAL_ERROR"
    assert "sensitive internal detail" not in resp.text
    assert "Traceback" not in resp.text


def test_app_error_maps_to_standard_error_response() -> None:
    test_app = create_app(get_settings())

    @test_app.get("/api/_test/locked")
    def locked() -> None:
        raise AppError(ErrorCode.ACCOUNT_LOCKED, details={"retry_after_sec": 600})

    with TestClient(test_app) as client:
        resp = client.get("/api/_test/locked")
    assert resp.status_code == 423
    body = resp.json()
    assert body["error"]["code"] == "ACCOUNT_LOCKED"
    assert body["error"]["details"] == {"retry_after_sec": 600}


def test_extract_client_ip_from_trusted_proxy_with_ports() -> None:
    # Single entry with port (IIS ARR default behavior, R-48)
    assert extract_client_ip("127.0.0.1", "192.168.10.25:54321") == "192.168.10.25"
    # Multiple entries: take rightmost entry and strip port
    assert (
        extract_client_ip("127.0.0.1", "1.2.3.4, 10.20.30.40:61000")
        == "10.20.30.40"
    )
    # Bracketed IPv6 with port
    assert extract_client_ip("127.0.0.1", "[2001:db8::5]:44321") == "2001:db8::5"
    # Bracketed IPv6 without port
    assert extract_client_ip("127.0.0.1", "[2001:db8::5]") == "2001:db8::5"
    # Bracketed IPv6 with invalid non-numeric port suffix falls back to peer IP
    assert extract_client_ip("127.0.0.1", "[2001:db8::1]:notaport") == "127.0.0.1"
    assert extract_client_ip("127.0.0.1", "[2001:db8::1]extra") == "127.0.0.1"
    # Bare IPv6 without port
    assert extract_client_ip("127.0.0.1", "2001:db8::5") == "2001:db8::5"
    # Multiple header lines passed as sequence take rightmost entry of last header
    assert (
        extract_client_ip("127.0.0.1", ["10.0.0.1", "203.0.113.9:51234"])
        == "203.0.113.9"
    )
    # Malformed header falls back to peer IP
    assert extract_client_ip("127.0.0.1", "not-an-ip:1234") == "127.0.0.1"


def test_extract_client_ip_ignores_forwarded_header_for_untrusted_peer() -> None:
    assert extract_client_ip("10.0.0.88", "203.0.113.9:12345") == "10.0.0.88"
    assert extract_client_ip("192.168.1.9", "127.0.0.1") == "192.168.1.9"
    assert strip_ip_port("10.1.2.3:8080") == "10.1.2.3"


@pytest.mark.anyio
async def test_client_ip_dependency_in_asgi_request() -> None:
    test_app = create_app(get_settings())

    @test_app.get("/api/_test/ip")
    def read_ip(client_ip: str = Depends(get_client_ip)) -> dict[str, str]:
        return {"ip": client_ip}

    trusted_transport = httpx.ASGITransport(app=test_app, client=("127.0.0.1", 50000))
    async with httpx.AsyncClient(transport=trusted_transport, base_url="http://test") as client:
        resp = await client.get(
            "/api/_test/ip",
            headers={"X-Forwarded-For": "8.8.8.8, 172.16.5.9:51234"},
        )
        assert resp.status_code == 200
        assert resp.json() == {"ip": "172.16.5.9"}

        # Multiple X-Forwarded-For header lines must combine in order and take rightmost
        multi_resp = await client.get(
            "/api/_test/ip",
            headers=[
                ("X-Forwarded-For", "10.0.0.1"),
                ("X-Forwarded-For", "203.0.113.9:51234"),
            ],
        )
        assert multi_resp.status_code == 200
        assert multi_resp.json() == {"ip": "203.0.113.9"}

    untrusted_transport = httpx.ASGITransport(app=test_app, client=("10.1.1.50", 50000))
    async with httpx.AsyncClient(transport=untrusted_transport, base_url="http://test") as client:
        resp = await client.get(
            "/api/_test/ip",
            headers=[
                ("X-Forwarded-For", "10.0.0.1"),
                ("X-Forwarded-For", "172.16.5.9:51234"),
            ],
        )
    assert resp.status_code == 200
    assert resp.json() == {"ip": "10.1.1.50"}


def test_config_validation_and_url_normalization() -> None:
    env = _valid_env()
    settings = load_settings(env=env, load_dotenv_file=False)
    assert settings.sqlalchemy_database_url == "postgresql+psycopg://127.0.0.1/wanlong_test"
    assert normalize_sqlalchemy_url("postgresql+psycopg://127.0.0.1/db") == (
        "postgresql+psycopg://127.0.0.1/db"
    )
    assert len(settings.data_enc_key_bytes) == 32
    assert is_lan_ip("10.1.2.3", settings.lan_cidrs) is True
    assert is_lan_ip("127.0.0.1", settings.lan_cidrs) is True
    assert is_lan_ip("203.0.113.10", settings.lan_cidrs) is False

    # Missing required env var must fail
    missing_env = dict(env)
    del missing_env["PHONE_HMAC_KEY"]
    with pytest.raises(ConfigError, match="PHONE_HMAC_KEY"):
        load_settings(env=missing_env, load_dotenv_file=False)

    # Wrong DATA_ENC_KEY length must fail
    short_key_env = dict(env)
    short_key_env["DATA_ENC_KEY"] = base64.b64encode(b"short").decode("ascii")
    with pytest.raises(ConfigError, match="32"):
        load_settings(env=short_key_env, load_dotenv_file=False)


def test_os_env_overrides_dotenv(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "prod")
    settings = load_settings(load_dotenv_file=True)
    assert settings.app_env == "prod"
