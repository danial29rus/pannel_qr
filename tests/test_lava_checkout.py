import os
import json
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from app.payments.lava_checkout import LavaCheckoutRejected, LavaCheckoutResolver, StaticAssetCache, _response_qr, _websocket_qr, _safe_pay_form_state, direct_nspk_url, is_lava_checkout, sbp_page_url


INVOICE = "https://pay.lava.ru/invoice/9bb1bbce-3ebb-4b38-b619-bebeaa7ecb0b"
INVOICE_ID = INVOICE.rsplit("/", 1)[1]


def test_pay_form_diagnostics_never_include_provider_secrets():
    state = _safe_pay_form_state({"status": 400, "error": "private-token",
        "data": {"url": "https://example.com/private-token", "fingerprint": True,
                 "step_two_type": "private-token", "amount": 100, "qr_code": "private-token"}})
    assert state == {"api_status": 400, "error_present": True, "direct_qr_present": False, "fingerprint": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("error,code", [(TimeoutError("private-token"), "timeout"),
                                      (RuntimeError("private-token"), "browser_error"),
                                      (LavaCheckoutRejected("private-token"), "provider_rejected")])
async def test_failure_logs_classification_without_exception_secrets(monkeypatch, caplog, error, code):
    import app.payments.lava_checkout as checkout
    from types import SimpleNamespace
    resolver = SimpleNamespace(resolve=AsyncMock(side_effect=error))
    monkeypatch.setattr(checkout, "_resolver", resolver)
    url, details = await checkout.get_lava_sbp_url(INVOICE)
    assert url is None and details["error_code"] == code
    assert "private-token" not in caplog.text
    assert INVOICE not in caplog.text
    assert "private-token" not in str(details)


@pytest.mark.asyncio
@pytest.mark.parametrize("http_status,api_status", [(200, 400), (403, 400), (200, 403)])
async def test_browser_timeout_keeps_safe_progress_diagnostics(monkeypatch, http_status, api_status):
    if not os.environ.get("RUN_BROWSER_TESTS"):
        pytest.skip("Set RUN_BROWSER_TESTS=1 to run Chromium fixture tests")
    from playwright.async_api import BrowserContext
    original_new_page = BrowserContext.new_page

    async def fixture_page(context):
        page = await original_new_page(context)
        await page.route("https://pay.lava.ru/**", lambda route: route.fulfill(
            content_type="text/html", body='<script>fetch("https://a.lava.ru/api/v1/finance/pay-form/step-one"); throw new Error("private-token")</script>'))
        await page.route("https://a.lava.ru/**", lambda route: route.fulfill(
            status=http_status, content_type="text/html", body=json.dumps({"status": api_status, "error": "private-token", "data": {"fingerprint": True}})))
        return page

    monkeypatch.setattr(BrowserContext, "new_page", fixture_page)
    resolver = LavaCheckoutResolver(channel=os.environ.get("BROWSER_TEST_CHANNEL"))
    diagnostics = {}
    try:
        with pytest.raises(LavaCheckoutRejected if api_status == 403 else TimeoutError):
            await resolver.resolve(INVOICE, timeout=3, _diagnostics=diagnostics)
        assert diagnostics["navigation_http_status"] == 200
        assert diagnostics["step_one_http_status"] == http_status
        if http_status == 200:
            assert diagnostics["step_one_state"] == {"api_status": api_status, "error_present": True,
                                                     "direct_qr_present": False, "fingerprint": True}
        assert diagnostics["page_errors"] == 1
        assert diagnostics["websocket_opened"] == 0
        assert "private-token" not in str(diagnostics)
        assert INVOICE not in str(diagnostics)
    finally:
        await resolver.close()


@pytest.mark.parametrize("binary", [False, True])
def test_websocket_payment_data_requires_matching_invoice(binary):
    payload = {"invoice_id": INVOICE_ID, "type": "update_payment_data",
               "data": {"url": "https://qr.nspk.ru/SOCKET", "qr_code": "data:image/png;base64,ignored"}}
    def frame():
        value = json.dumps(payload)
        return value.encode() if binary else value
    assert _websocket_qr(frame(), INVOICE_ID) == "https://qr.nspk.ru/SOCKET"
    assert _websocket_qr(frame(), "another-invoice") is None
    payload["type"] = "status"
    assert _websocket_qr(frame(), INVOICE_ID) is None
    payload["type"] = "update_payment_data"
    payload["data"]["url"] = "https://qr.nspk.ru.evil.example/SOCKET"
    assert _websocket_qr(frame(), INVOICE_ID) is None


@pytest.mark.parametrize("message", [None, {}, "null", "[]", "{", b"\xff", "x" * (1024 * 1024 + 1)])
def test_websocket_ignores_invalid_frames(message):
    assert _websocket_qr(message, INVOICE_ID) is None


@pytest.mark.asyncio
async def test_browser_returns_websocket_qr_without_dom_or_http_qr(monkeypatch):
    if not os.environ.get("RUN_BROWSER_TESTS"):
        pytest.skip("Set RUN_BROWSER_TESTS=1 to run Chromium fixture tests")
    from playwright.async_api import BrowserContext, WebSocket
    from websockets.asyncio.server import serve
    original_new_page = BrowserContext.new_page
    original_socket_url = WebSocket.url

    async def subscribed(socket):
        assert json.loads(await socket.recv()) == {"invoice_id": INVOICE_ID}
        await socket.send("malformed")
        await socket.send(json.dumps({"invoice_id": "other", "type": "update_payment_data",
                                      "data": {"url": "https://qr.nspk.ru/WRONG"}}))
        await socket.send(json.dumps({"invoice_id": INVOICE_ID, "type": "update_payment_data",
                                      "data": {"url": "https://qr.nspk.ru/SOCKET"}}))
        await socket.wait_closed()

    async with serve(subscribed, "127.0.0.1", 0) as server:
        fixture_url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/invoice"
        # Use a real local WebSocket server: route_web_socket mocks do not emit
        # the browser's network framereceived event. Only remap its test URL.
        monkeypatch.setattr(WebSocket, "url", property(lambda socket:
            "wss://ws.lava.ru/invoice" if original_socket_url.fget(socket) == fixture_url
            else original_socket_url.fget(socket)))

        async def fixture_page(context):
            page = await original_new_page(context)
            await context.grant_permissions(["local-network-access"], origin="https://pay.lava.ru")
            html = ('<html><body>No QR in DOM<script>const socket = new WebSocket('
                    + json.dumps(fixture_url) + '); socket.onopen = () => socket.send('
                    + json.dumps(json.dumps({"invoice_id": INVOICE_ID})) + ');</script></body></html>')
            await page.route("https://pay.lava.ru/**", lambda route: route.fulfill(
                content_type="text/html", body=html))
            return page

        monkeypatch.setattr(BrowserContext, "new_page", fixture_page)
        resolver = LavaCheckoutResolver(channel=os.environ.get("BROWSER_TEST_CHANNEL"))
        try:
            result = await resolver.resolve(INVOICE, timeout=10)
            assert result.url == "https://qr.nspk.ru/SOCKET"
            assert result.source == result.response_stage == "websocket"
            assert result.response_http_status is None
            assert "qr_ready_ms" in result.timings_ms
        finally:
            await resolver.close()


def test_step_one_body_202_with_ready_url_is_accepted():
    payload = {"data": {"url": "https://qr.nspk.ru/TEST", "step_two_type": "qr", "fingerprint": False},
               "status": 202, "status_check": False, "error": None}
    assert _response_qr(payload) == "https://qr.nspk.ru/TEST"


def test_static_cache_is_bounded_and_expires(monkeypatch):
    import app.payments.lava_checkout as checkout
    clock = [100.0]
    monkeypatch.setattr(checkout.time, "monotonic", lambda: clock[0])
    cache = StaticAssetCache(max_bytes=6, max_entries=2, ttl=30)
    headers = {"content-type": "application/javascript", "cache-control": "public,max-age=5", "content-encoding": "gzip"}
    first, second = "https://pay.lava.ru/assets/first-Abc12345.js", "https://pay.lava.ru/assets/second-Abc12345.js"
    assert cache.put(first, b"1234", headers)
    assert "content-encoding" not in cache.get(first)[1]
    assert cache.put(second, b"5678", headers)
    assert cache.get(first) is None  # Byte budget evicted the older asset.
    clock[0] = 106.0
    assert cache.get(second) is None  # Honour the shorter server max-age.


@pytest.mark.parametrize("url,headers", [
    (INVOICE, {"content-type": "application/javascript"}),
    ("https://a.lava.ru/api/v1/finance/pay-form/step-one", {"content-type": "application/javascript"}),
    ("https://pay.lava.ru/assets/index-Abc12345.js?invoice=private", {"content-type": "application/javascript"}),
    ("https://pay.lava.ru/assets/index-Abc12345.js", {"content-type": "application/json"}),
    ("https://pay.lava.ru/assets/index-Abc12345.js", {"content-type": "application/javascript", "set-cookie": "private"}),
    ("https://pay.lava.ru/assets/index-Abc12345.js", {"content-type": "application/javascript", "cache-control": "no-store"}),
    ("https://pay.lava.ru/assets/index-Abc12345.js", {"content-type": "application/javascript", "vary": "Cookie"}),
])
def test_static_cache_never_shares_invoice_data_or_private_responses(url, headers):
    cache = StaticAssetCache()
    assert not cache.put(url, b"private", headers)
    assert cache.get(url) is None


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
        assert first.response_stage == ("step-one" if source == "response" else "dom")
        assert first.elapsed_ms > 0 and second.elapsed_ms > 0
        assert "browser_startup_ms" in second.timings_ms
        print(f"fixture {source}: cold={first.elapsed_ms} ms warm={second.elapsed_ms} ms")
    finally:
        await resolver.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("http_status", [200, 202])
async def test_ready_step_one_does_not_wait_for_dom_or_step_two(monkeypatch, http_status):
    if not os.environ.get("RUN_BROWSER_TESTS"):
        pytest.skip("Set RUN_BROWSER_TESTS=1 to run Chromium fixture tests")
    import asyncio
    from playwright.async_api import BrowserContext, Error
    original_new_page = BrowserContext.new_page
    dom_loaded = []

    async def fixture_page(context):
        page = await original_new_page(context)
        page.on("domcontentloaded", lambda *_: dom_loaded.append(True))
        await page.route("https://pay.lava.ru/invoice/**", lambda route: route.fulfill(
            content_type="text/html", body='<html><script>fetch("https://a.lava.ru/api/v1/finance/pay-form/step-one")</script><script defer src="/late-script.js"></script></html>'))

        async def late_script(route):
            await asyncio.sleep(4)
            try:
                await route.fulfill(content_type="application/javascript", body="")
            except Error:
                pass  # The context is already closed after obtaining the QR.

        await page.route("https://pay.lava.ru/late-script.js", late_script)
        # Match the actual PHP response: JSON body, text/html content type and
        # API status=202/status_check=false despite an already usable data.url.
        await page.route("https://a.lava.ru/**", lambda route: route.fulfill(
            status=http_status, content_type="text/html; charset=UTF-8",
            headers={"Access-Control-Allow-Origin": "https://pay.lava.ru"},
            body='{"data":{"url":"https://qr.nspk.ru/READY","step_two_type":"qr"},"status":202,"status_check":false,"error":null}',
        ))
        return page

    monkeypatch.setattr(BrowserContext, "new_page", fixture_page)
    resolver = LavaCheckoutResolver(channel=os.environ.get("BROWSER_TEST_CHANNEL"))
    try:
        result = await resolver.resolve(INVOICE, timeout=10)
        assert result.url == "https://qr.nspk.ru/READY"
        assert result.response_stage == "step-one"
        assert result.response_http_status == http_status
        assert result.response_api_status == 202
        assert "lava_step_two_ms" not in result.timings_ms
        assert not dom_loaded
    finally:
        await resolver.close()


@pytest.mark.asyncio
async def test_browser_reuses_public_js_but_fetches_each_invoice_fresh(monkeypatch):
    if not os.environ.get("RUN_BROWSER_TESTS"):
        pytest.skip("Set RUN_BROWSER_TESTS=1 to run Chromium fixture tests")
    from playwright.async_api import BrowserContext, Route
    import asyncio
    original_new_page, original_continue = BrowserContext.new_page, Route.continue_
    downloads = []
    pages = []

    async def continue_request(route, **kwargs):
        if route.request.url == "https://pay.lava.ru/assets/fixture-Abc12345.js":
            downloads.append(route.request.url)
            await route.fulfill(content_type="application/javascript", headers={"cache-control": "public,max-age=3600"},
                                body='fetch("https://a.lava.ru/api/v1/finance/pay-form/step-one")')
        else:
            await original_continue(route, **kwargs)

    async def fixture_page(context):
        page = await original_new_page(context)
        pages.append(page)
        index = len(pages)
        await page.route("https://pay.lava.ru/invoice/**", lambda route: route.fulfill(
            content_type="text/html", body='<html><script src="/assets/fixture-Abc12345.js"></script></html>'))

        async def api_response(route):
            await asyncio.sleep(0.05)
            await route.fulfill(content_type="application/json", headers={"Access-Control-Allow-Origin": "https://pay.lava.ru"},
                                body='{"data":{"url":"https://qr.nspk.ru/TEST-' + str(index) + '"}}')

        await page.route("https://a.lava.ru/**", api_response)
        return page

    monkeypatch.setattr(Route, "continue_", continue_request)
    monkeypatch.setattr(BrowserContext, "new_page", fixture_page)
    resolver = LavaCheckoutResolver(channel=os.environ.get("BROWSER_TEST_CHANNEL"))
    try:
        first = await resolver.resolve(INVOICE, timeout=10)
        second = await resolver.resolve(INVOICE[:-1] + "c", timeout=10)
        assert first.url == "https://qr.nspk.ru/TEST-1"
        assert second.url == "https://qr.nspk.ru/TEST-2"
        assert len(downloads) == 1
        assert first.static_cache_misses == 1 and second.static_cache_hits == 1
        assert "lava_step_one_ms" in second.timings_ms
    finally:
        await resolver.close()
