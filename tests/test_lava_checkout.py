import os
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from app.payments.lava_checkout import LavaCheckoutResolver, direct_nspk_url, is_lava_checkout, sbp_page_url


INVOICE = "https://pay.lava.ru/invoice/9bb1bbce-3ebb-4b38-b619-bebeaa7ecb0b"


def test_lava_url_validation():
    assert sbp_page_url(INVOICE + "?lang=en").endswith("/sbp?lang=ru")
    for url in ["https://evil.example/invoice/abc", "https://pay.lava.ru@evil.example/invoice/abc", INVOICE + "/../test", "https://pay.lava.ru/invoice/not-a-uuid"]:
        assert not is_lava_checkout(url)
    assert direct_nspk_url("https://qr.nspk.ru/TEST")
    assert direct_nspk_url("https://qr.nspk.ru.evil.example/TEST") is None
    assert direct_nspk_url("https://qr.nspk.ru/") is None


@pytest.mark.asyncio
async def test_nova_resolves_lava_without_payhot_retries(monkeypatch):
    from app.payments.adapters import nova
    from app.payments.adapters.base import CreatePaymentRequest
    from app.db.models import TransactionDirection
    request = CreatePaymentRequest(reference="9bb1bbce-3ebb-4b38-b619-bebeaa7ecb0b", amount=Decimal("500"),
                                   currency="RUB", direction=TransactionDirection.incoming, description=None, extra={})
    adapter = nova.NovaAdapter({"token": "test"})
    monkeypatch.setattr(adapter, "_request", AsyncMock(return_value={
        "transaction_id": request.reference, "amount_rub": 500, "status": "pending", "payment_url": INVOICE,
    }))
    resolve = AsyncMock(return_value=("https://qr.nspk.ru/TEST", {"source": "response", "elapsed_ms": 300}))
    monkeypatch.setattr(nova, "get_lava_sbp_url", resolve)
    payhot = AsyncMock()
    monkeypatch.setattr(adapter, "_payhot_qr_url", payhot)
    payment = await adapter.create_payment(request)
    assert payment.payload["payment_url"] == "https://qr.nspk.ru/TEST"
    resolve.assert_awaited_once_with(INVOICE)
    payhot.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["response", "dom"])
async def test_browser_extracts_dynamic_qr_and_reuses_process(monkeypatch, source):
    if not os.environ.get("RUN_BROWSER_TESTS"):
        pytest.skip("Set RUN_BROWSER_TESTS=1 to run Chromium fixture tests")
    from playwright.async_api import BrowserContext
    original_new_page = BrowserContext.new_page

    async def fixture_page(context):
        page = await original_new_page(context)
        if source == "response":
            html = '<script>fetch("https://a.lava.ru/api/v1/finance/pay-form/step-one").then(r=>r.json())</script>'
        else:
            html = '<script>setTimeout(()=>{document.body.innerHTML=\'<a href="https://qr.nspk.ru/TEST">QR</a>\'},100)</script>'
        await page.route("https://pay.lava.ru/**", lambda route: route.fulfill(content_type="text/html", body=html))
        await page.route("https://a.lava.ru/**", lambda route: route.fulfill(
            content_type="application/json", headers={"Access-Control-Allow-Origin": "https://pay.lava.ru"},
            body='{"data":{"url":"https://qr.nspk.ru/TEST"}}',
        ))
        return page

    monkeypatch.setattr(BrowserContext, "new_page", fixture_page)
    resolver = LavaCheckoutResolver(channel=os.environ.get("BROWSER_TEST_CHANNEL"))
    try:
        first = await resolver.resolve(INVOICE, timeout=10)
        browser = resolver._browser
        second = await resolver.resolve(INVOICE, timeout=10)
        assert resolver._browser is browser
        assert first.url == second.url == "https://qr.nspk.ru/TEST"
        assert first.source == second.source == source
        assert first.elapsed_ms > 0 and second.elapsed_ms > 0
        print(f"fixture {source}: cold={first.elapsed_ms} ms warm={second.elapsed_ms} ms")
    finally:
        await resolver.close()
