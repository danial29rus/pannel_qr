from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.api.schemas import TransactionCreate
from app.core.request_timing import request_started_at
from app.db.models import TransactionState
from app.payments.adapters.base import ProviderPayment
from app.payments import service


@pytest.mark.asyncio
@pytest.mark.parametrize("payment_url,expected", [("https://qr.nspk.ru/TEST", 1234), ("https://checkout.example/pay", None), (None, None)])
async def test_qr_duration_includes_server_request_time_and_survives_status_update(monkeypatch, payment_url, expected):
    provider = SimpleNamespace(id=uuid4(), adapter_type="demo", settings={}, credentials_encrypted={})
    adapter = SimpleNamespace(create_payment=AsyncMock(return_value=ProviderPayment(
        external_id="remote-1", state=TransactionState.pending, payload={"payment_url": payment_url},
    )))
    monkeypatch.setattr(service.ProjectDAO, "get_for_update", AsyncMock(return_value=SimpleNamespace(is_active=True)))
    monkeypatch.setattr(service.TransactionDAO, "get_by_idempotency", AsyncMock(return_value=None))
    monkeypatch.setattr(service.TransactionDAO, "create", AsyncMock())
    monkeypatch.setattr(service.ProviderRequestAttemptDAO, "append", AsyncMock())
    monkeypatch.setattr(service.TransactionEventDAO, "append", AsyncMock())
    monkeypatch.setattr(service.RoutingService, "resolve_provider", AsyncMock(return_value=provider))
    monkeypatch.setattr(service.OperationalPolicyService, "assert_allows", AsyncMock())
    monkeypatch.setattr(service, "assert_limits", AsyncMock())
    monkeypatch.setattr(service.registry, "get", lambda *_: adapter)
    monkeypatch.setattr(service.time, "perf_counter", lambda: 101.234)
    token = request_started_at.set(100.0)
    try:
        transaction = await service.create_transaction(
            SimpleNamespace(), TransactionCreate(project_id=uuid4(), amount=Decimal("100"), currency="RUB"), "timing-test",
        )
    finally:
        request_started_at.reset(token)
    assert transaction.qr_acquisition_ms == expected
    timings = transaction.extra.get("_qr_timings_ms")
    if expected is not None:
        assert "provider_total_ms" in timings
    else:
        assert timings is None
    await service.apply_provider_update(None, transaction, ProviderPayment(external_id="remote-1", state=TransactionState.pending, payload={"status": "pending"}))
    assert transaction.qr_acquisition_ms == expected
    assert transaction.extra.get("_qr_timings_ms") == timings


@pytest.mark.asyncio
async def test_idempotent_request_preserves_original_duration(monkeypatch):
    original = SimpleNamespace(amount=Decimal("100"), currency="RUB", user_id=None, direction="incoming", qr_acquisition_ms=321)
    monkeypatch.setattr(service.ProjectDAO, "get_for_update", AsyncMock(return_value=SimpleNamespace(is_active=True)))
    monkeypatch.setattr(service.TransactionDAO, "get_by_idempotency", AsyncMock(return_value=original))
    returned = await service.create_transaction(None, TransactionCreate(project_id=uuid4(), amount=Decimal("100"), currency="RUB"), "existing")
    assert returned is original and returned.qr_acquisition_ms == 321
