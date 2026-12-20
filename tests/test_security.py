import asyncio
import os
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.api import login_limits
from app.api.security import require_roles
from app.core.config import Settings
from app.core.outbound_http import PublicHTTPSTransport, validate_public_https_url
from app.db.models import ActorRole


@pytest.mark.parametrize("url", [
    "http://example.com/", "file:///etc/passwd", "https://127.0.0.1/", "https://10.1.1.1/",
    "https://169.254.169.254/", "https://[::1]/", "https://[::ffff:127.0.0.1]/",
    "https://[64:ff9b::7f00:1]/", "https://[2002:7f00:1::]/",
    "https://localhost/", "https://service.internal/", "https://user:password@example.com/",
    "https://example.com:8443/", "https://example.com/#fragment", "https://example.com/\nabc",
])
def test_callback_rejects_nonpublic_or_ambiguous_urls(url):
    with pytest.raises(ValueError):
        validate_public_https_url(url)


@pytest.mark.asyncio
@pytest.mark.parametrize("ips,allowed", [(["93.184.215.14"], True), (["127.0.0.1"], False), (["93.184.215.14", "192.168.1.1"], False)])
async def test_callback_dns_validation_and_connection_pinning(monkeypatch, ips, allowed):
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", AsyncMock(return_value=[
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443)) for ip in ips
    ]))
    connected = []

    async def connect(_transport, request):
        connected.append(request)
        return httpx.Response(204)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", connect)
    async with PublicHTTPSTransport() as transport:
        request = httpx.Request("POST", "https://merchant.example/status", content=b"test")
        if allowed:
            await transport.handle_async_request(request)
            assert connected[0].url.host == ips[0]
            assert connected[0].headers["Host"] == "merchant.example"
            assert connected[0].extensions["sni_hostname"] == "merchant.example"
        else:
            with pytest.raises(httpx.ConnectError):
                await transport.handle_async_request(request)
            assert not connected


@pytest.mark.asyncio
async def test_rate_limit_runs_before_login_body_validation_and_fails_closed(monkeypatch):
    app = FastAPI()
    app.add_middleware(login_limits.LoginRateLimitMiddleware)

    @app.post("/api/v1/auth/login")
    async def login():
        raise AssertionError("Blocked request reached the handler")

    checker = AsyncMock(side_effect=HTTPException(429, "Try later", headers={"Retry-After": "60"}))
    monkeypatch.setattr(login_limits, "check_login_budget", checker)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://panel.test") as client:
        response = await client.post("/api/v1/auth/login", content=b"not-json", headers={"X-Forwarded-For": "forged-ip"})
        assert response.status_code == 429
        assert response.headers["Retry-After"] == "60"
        assert checker.await_args.args[0] != "forged-ip"
        checker.side_effect = RuntimeError("DB unavailable")
        assert (await client.post("/api/v1/auth/login")).status_code == 503


def test_production_cannot_disable_authentication():
    with pytest.raises(ValueError, match="ENFORCE_AUTH"):
        Settings(_env_file=None, environment="production", enforce_auth=False)


@pytest.mark.asyncio
async def test_viewer_cannot_use_admin_endpoints(monkeypatch):
    from app.api import security
    settings = SimpleNamespace(enforce_auth=True, environment="production", panel_session_secret="", admin_token="admin-secret", operator_token="", viewer_token="viewer-secret")
    monkeypatch.setattr(security, "get_settings", lambda: settings)
    monkeypatch.setattr(security, "session_role", lambda _: None)
    guard = require_roles(ActorRole.admin)
    with pytest.raises(HTTPException) as exc:
        await guard(x_panel_token="viewer-secret", authorization=None)
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        await guard(x_panel_token="неверный-токен", authorization=None)
    assert exc.value.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("distributed", [False, True])
async def test_real_postgres_login_budget_is_atomic(monkeypatch, distributed):
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to a disposable migrated database")
    from sqlalchemy import delete, update, func, text
    from app.db.models import LoginRateLimit
    engine = create_async_engine(url, poolclass=NullPool)
    sessions = async_sessionmaker(engine)
    monkeypatch.setattr(login_limits, "SessionLocal", sessions)
    monkeypatch.setattr(login_limits, "get_settings", lambda: SimpleNamespace(
        login_attempts_per_minute=60 if distributed else 5,
        login_global_attempts_per_minute=5 if distributed else 60,
    ))
    try:
        async with sessions.begin() as session:
            await session.execute(delete(LoginRateLimit))
        results = await asyncio.gather(*[
            login_limits.check_login_budget(f"198.51.100.{i if distributed else 1}") for i in range(20)
        ], return_exceptions=True)
        assert sum(result is None for result in results) == 5
        assert all(result is None or isinstance(result, HTTPException) and result.status_code == 429 for result in results)
        async with sessions.begin() as session:
            await session.execute(update(LoginRateLimit).values(window_start=func.now() - text("interval '61 seconds'")))
        await login_limits.check_login_budget("198.51.100.1")
    finally:
        await engine.dispose()
