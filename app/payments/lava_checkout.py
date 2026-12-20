"""Resolve Lava checkout links through the normal browser flow.

A shared Chromium process avoids startup on every order. Cookies/pages are
isolated per invoice. The first valid NSPK URL from HTTP, WebSocket or DOM
wins; images, fonts and unrelated third-party requests are not needed.
"""
import asyncio
import json
import logging
from collections import OrderedDict
import time
from dataclasses import dataclass, field
import re
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

from app.core.config import get_settings


_STATIC_ASSET = re.compile(r"^/assets/[A-Za-z0-9_@.-]+-[A-Za-z0-9_-]{6,}\.(?:js|css)$")
logger = logging.getLogger(__name__)


class LavaCheckoutRejected(Exception):
    """The hosted form reported an explicit rejection, rather than a pending QR."""


class StaticAssetCache:
    """Bounded cache for public, versioned Lava JS/CSS only; never payment data."""
    def __init__(self, *, max_bytes=16 * 1024 * 1024, max_entries=128, ttl=3600):
        self.max_bytes, self.max_entries, self.ttl = max_bytes, max_entries, ttl
        self._items = OrderedDict()
        self._bytes = 0

    @staticmethod
    def eligible(url: str) -> bool:
        parsed = urlsplit(url)
        return (parsed.scheme == "https" and parsed.netloc == "pay.lava.ru"
                and not parsed.query and not parsed.fragment and bool(_STATIC_ASSET.fullmatch(parsed.path)))

    def get(self, url: str):
        entry = self._items.get(url)
        if entry is None:
            return None
        if entry[0] <= time.monotonic():
            self._bytes -= len(self._items.pop(url)[1])
            return None
        self._items.move_to_end(url)
        return entry[1], dict(entry[2])

    def put(self, url: str, body: bytes, headers: dict) -> bool:
        control = headers.get("cache-control", "").lower()
        content_type = headers.get("content-type", "").lower()
        vary = headers.get("vary", "").lower()
        if (not self.eligible(url) or len(body) > self.max_bytes or "set-cookie" in headers
                or "no-store" in control or "no-cache" in control or "private" in control
                or any(name in vary for name in ("cookie", "authorization", "*"))
                or not any(kind in content_type for kind in ("javascript", "text/css"))):
            return False
        max_age = re.search(r"(?:^|,)\s*max-age=(\d+)", control)
        ttl = min(self.ttl, int(max_age.group(1))) if max_age else self.ttl
        if ttl <= 0:
            return False
        old = self._items.pop(url, None)
        if old is not None:
            self._bytes -= len(old[1])
        while self._items and (self._bytes + len(body) > self.max_bytes or len(self._items) >= self.max_entries):
            _, old = self._items.popitem(last=False)
            self._bytes -= len(old[1])
        # response.body() is decoded: replay neither Content-Encoding nor old
        # Content-Length, and never cache/replay cookies or authorization.
        safe_headers = {key: headers[key] for key in ("content-type", "cache-control", "access-control-allow-origin") if key in headers}
        self._items[url] = (time.monotonic() + ttl, body, safe_headers)
        self._bytes += len(body)
        return True


def direct_nspk_url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if parsed.scheme == "https" and parsed.netloc == "qr.nspk.ru" and parsed.path.strip("/"):
        return value
    return None


def sbp_page_url(value: str) -> str:
    parsed = urlsplit(value)
    parts = parsed.path.strip("/").split("/")
    if (parsed.scheme != "https" or parsed.netloc != "pay.lava.ru"
            or len(parts) not in (2, 3) or parts[0] != "invoice"
            or (len(parts) == 3 and parts[2] != "sbp") or "\\" in value):
        raise ValueError("Expected https://pay.lava.ru/invoice/UUID")
    invoice_id = str(UUID(parts[1]))
    return urlunsplit(("https", "pay.lava.ru", f"/invoice/{invoice_id}/sbp", "lang=ru", ""))


def is_lava_checkout(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        sbp_page_url(value)
        return True
    except ValueError:
        return False


def _response_qr(payload: object) -> str | None:
    # These are the payment data objects displayed by the hosted form. Do not
    # scan arbitrary strings (bank links, receipts or unrelated invoice data).
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    return direct_nspk_url(data.get("url"))


def _websocket_qr(message: object, invoice_id: str) -> str | None:
    # Payment frames include a base64 QR image. Bound parsing and never scan
    # unrelated messages or accept another invoice's payment data.
    if not isinstance(message, (str, bytes)) or len(message) > 1024 * 1024:
        return None
    try:
        payload = json.loads(message)
    except (ValueError, UnicodeError, RecursionError):
        return None
    if (not isinstance(payload, dict) or payload.get("type") != "update_payment_data"
            or payload.get("invoice_id") != invoice_id):
        return None
    return _response_qr(payload)


def _safe_pay_form_state(payload: object) -> dict:
    """Record protocol state, never provider messages, links or credentials."""
    if not isinstance(payload, dict):
        return {"object": False}
    state = {"error_present": payload.get("error") is not None}
    api_status = payload.get("status")
    if type(api_status) is int:
        state["api_status"] = api_status
    data = payload.get("data")
    if isinstance(data, dict):
        state["direct_qr_present"] = _response_qr(payload) is not None
        for key in ("fingerprint", "is_redirect", "is_need_get_info"):
            if type(data.get(key)) is bool:
                state[key] = data[key]
        if data.get("step_two_type") in ("qr", "redirect", "sbp"):
            state["step_two_type"] = data["step_two_type"]
    return state


@dataclass(frozen=True)
class LavaQrResult:
    url: str
    elapsed_ms: int
    source: str
    timings_ms: dict[str, int] = field(default_factory=dict)
    static_cache_hits: int = 0
    static_cache_misses: int = 0
    response_stage: str | None = None
    response_http_status: int | None = None
    response_api_status: int | None = None


class LavaCheckoutResolver:
    def __init__(self, *, channel=None, headed=False, concurrency=3):
        self.channel = channel
        self.headed = headed
        self._browser = None
        self._playwright = None
        self._start_lock = asyncio.Lock()
        self._slots = asyncio.Semaphore(concurrency)
        self._assets = StaticAssetCache()

    async def _get_browser(self):
        async with self._start_lock:
            if self._browser is None or not self._browser.is_connected():
                from playwright.async_api import async_playwright
                if self._playwright is None:
                    self._playwright = await async_playwright().start()
                self._browser = await self._playwright.chromium.launch(channel=self.channel, headless=not self.headed)
            return self._browser

    async def resolve(self, value: str, *, timeout=20, _diagnostics=None) -> LavaQrResult:
        target = sbp_page_url(value)
        invoice_id = urlsplit(target).path.split("/")[2]
        started = time.perf_counter()
        timings = {}
        diagnostics = _diagnostics if _diagnostics is not None else {}
        diagnostics.update(timings_ms=timings, websocket_opened=0, websocket_frames=0, websocket_sent=0, other_websockets=0,
                           websocket_errors=0, page_errors=0, request_failures=0,
                           blocked_scripts=0, pay_form_responses=0, invalid_json_responses=0)

        def count(key):
            diagnostics[key] += 1
        cache_counts = {"hits": 0, "misses": 0}
        # Bound queueing, browser startup, navigation and QR generation together.
        async with asyncio.timeout(timeout):
            async with self._slots:
                timings["browser_queue_ms"] = round((time.perf_counter() - started) * 1000)
                phase = time.perf_counter()
                browser = await self._get_browser()
                timings["browser_startup_ms"] = round((time.perf_counter() - phase) * 1000)
                phase = time.perf_counter()
                context = await browser.new_context(locale="ru-RU", service_workers="block")
                tasks = set()
                replayed_assets = set()
                try:
                    async def filter_request(route):
                        url = urlsplit(route.request.url)
                        if (url.scheme != "https" or url.netloc not in {"pay.lava.ru", "a.lava.ru"}
                                or route.request.resource_type in {"image", "media", "font"}):
                            if route.request.resource_type == "script":
                                count("blocked_scripts")
                            await route.abort()
                        else:
                            if route.request.method == "GET" and self._assets.eligible(route.request.url) and "authorization" not in route.request.headers:
                                cached = self._assets.get(route.request.url)
                                if cached is not None:
                                    cache_counts["hits"] += 1
                                    replayed_assets.add(route.request.url)
                                    await route.fulfill(status=200, body=cached[0], headers=cached[1])
                                    return
                                cache_counts["misses"] += 1
                            await route.continue_()

                    await context.route("**/*", filter_request)
                    page = await context.new_page()
                    timings["browser_context_ms"] = round((time.perf_counter() - phase) * 1000)
                    found = asyncio.get_running_loop().create_future()
                    network_started = {}

                    def request_started(request):
                        if urlsplit(request.url).netloc == "a.lava.ru":
                            network_started[request] = time.perf_counter()

                    page.on("request", request_started)
                    page.on("pageerror", lambda *_: count("page_errors"))

                    def request_failed(request):
                        if (urlsplit(request.url).netloc in {"pay.lava.ru", "a.lava.ru"}
                                and request.resource_type not in {"image", "media", "font"}):
                            count("request_failures")
                            failure = request.failure or ""
                            diagnostics["last_request_error"] = failure if re.fullmatch(r"net::ERR_[A-Z_]{1,80}", failure) else "other"

                    page.on("requestfailed", request_failed)

                    async def read_response(response):
                        parsed = urlsplit(response.url)
                        if self._assets.eligible(response.url) and response.status == 200 and "authorization" not in response.request.headers:
                            if response.url in replayed_assets:
                                return
                            try:
                                self._assets.put(response.url, await response.body(), response.headers)
                            except Exception:
                                pass
                            return
                        if parsed.netloc != "a.lava.ru" or not parsed.path.startswith("/api/v1/finance/pay-form/"):
                            return
                        count("pay_form_responses")
                        # Fixed labels only: never record URLs, response bodies,
                        # socket contents or JavaScript exception messages.
                        label = {"/api/v1/finance/pay-form/invoices/info": "info_http_status",
                                 "/api/v1/finance/pay-form/step-one": "step_one_http_status",
                                 "/api/v1/finance/pay-form/step-two/sbp": "step_two_http_status",
                                 "/api/v1/finance/pay-form/step-two/sbp-url": "step_two_http_status"}.get(parsed.path, "other_pay_form_http_status")
                        diagnostics[label] = response.status
                        if not 200 <= response.status < 300:
                            return
                        try:
                            payload = await response.json()
                            diagnostics[label.replace("_http_status", "_state")] = _safe_pay_form_state(payload)
                            url = _response_qr(payload)
                        except Exception:
                            count("invalid_json_responses")
                            return
                        if (isinstance(payload, dict) and payload.get("status") == 403
                                and payload.get("error") is not None and not url):
                            if not found.done():
                                found.set_exception(LavaCheckoutRejected("Lava rejected payment preparation (API status 403)"))
                            return
                        key = {"/api/v1/finance/pay-form/invoices/info": "lava_info_ms",
                               "/api/v1/finance/pay-form/step-one": "lava_step_one_ms",
                               "/api/v1/finance/pay-form/step-two/sbp": "lava_step_two_ms",
                               "/api/v1/finance/pay-form/step-two/sbp-url": "lava_step_two_ms"}.get(parsed.path)
                        request_start = network_started.pop(response.request, None)
                        if key and request_start is not None:
                            timings[key] = timings.get(key, 0) + round((time.perf_counter() - request_start) * 1000)
                        if url and not found.done():
                            timings["qr_ready_ms"] = round((time.perf_counter() - started) * 1000)
                            stage = {"lava_info_ms": "invoice-info", "lava_step_one_ms": "step-one",
                                     "lava_step_two_ms": "step-two"}.get(key, "pay-form")
                            found.set_result((url, "response", stage, response.status,
                                              payload.get("status") if isinstance(payload.get("status"), int) else None))

                    def response_received(response):
                        task = asyncio.create_task(read_response(response))
                        tasks.add(task)
                        task.add_done_callback(tasks.discard)

                    page.on("response", response_received)

                    def frame_received(message):
                        count("websocket_frames")
                        if found.done():
                            return
                        url = _websocket_qr(message, invoice_id)
                        if url:
                            timings["qr_ready_ms"] = round((time.perf_counter() - started) * 1000)
                            found.set_result((url, "websocket", "websocket", None, None))

                    def websocket_opened(socket):
                        # Observe the hosted form's own connection; no extra
                        # subscriptions, credentials or payment requests.
                        if socket.url == "wss://ws.lava.ru/invoice":
                            count("websocket_opened")
                            socket.on("framereceived", frame_received)
                            socket.on("framesent", lambda *_: count("websocket_sent"))
                            socket.on("socketerror", lambda *_: count("websocket_errors"))
                        else:
                            count("other_websockets")

                    page.on("websocket", websocket_opened)
                    phase = time.perf_counter()
                    # Do not gate a valid QR response on stylesheet/module loading
                    # or DOMContentLoaded. The page continues loading normally.
                    navigation = await page.goto(target, wait_until="commit", timeout=timeout * 1000)
                    diagnostics["navigation_http_status"] = navigation.status if navigation else None
                    timings["checkout_navigation_ms"] = round((time.perf_counter() - phase) * 1000)
                    phase = time.perf_counter()

                    async def read_dom():
                        link = page.locator('a[href^="https://qr.nspk.ru/"]').first
                        await link.wait_for(state="attached", timeout=timeout * 1000)
                        url = direct_nspk_url(await link.get_attribute("href"))
                        if url and not found.done():
                            timings["qr_ready_ms"] = round((time.perf_counter() - started) * 1000)
                            found.set_result((url, "dom", "dom", None, None))

                    dom_task = asyncio.create_task(read_dom())
                    tasks.add(dom_task)
                    url, source, stage, http_status, api_status = await found
                    timings["checkout_wait_ms"] = round((time.perf_counter() - phase) * 1000)
                    return LavaQrResult(url, max(0, round((time.perf_counter() - started) * 1000)), source,
                                        timings, cache_counts["hits"], cache_counts["misses"], stage, http_status, api_status)
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    await context.close()

    async def close(self):
        if self._browser is not None:
            await self._browser.close()
            self._browser = None
        if self._playwright is not None:
            await self._playwright.stop()
            self._playwright = None


_resolver = None


async def get_lava_sbp_url(value: str) -> tuple[str | None, dict]:
    global _resolver
    settings = get_settings()
    if _resolver is None:
        _resolver = LavaCheckoutResolver(channel=settings.lava_browser_channel, headed=settings.lava_browser_headed,
                                         concurrency=settings.lava_browser_concurrency)
    diagnostics = {}
    started = time.perf_counter()
    try:
        result = await _resolver.resolve(value, timeout=settings.lava_qr_timeout_seconds, _diagnostics=diagnostics)
        return result.url, {"elapsed_ms": result.elapsed_ms, "source": result.source, "timings_ms": result.timings_ms,
                            "static_cache_hits": result.static_cache_hits, "static_cache_misses": result.static_cache_misses,
                            "response_stage": result.response_stage, "response_http_status": result.response_http_status,
                            "response_api_status": result.response_api_status}
    except Exception as exc:
        # The checkout URL and browser exception can contain payment tokens.
        reason = ("provider_rejected" if isinstance(exc, LavaCheckoutRejected)
                  else "timeout" if isinstance(exc, TimeoutError) else "browser_error")
        elapsed_ms = round((time.perf_counter() - started) * 1000)
        logger.warning("Lava QR extraction failed reason=%s elapsed_ms=%s diagnostics=%s",
                       reason, elapsed_ms, diagnostics)
        message = {"timeout": "Lava QR extraction timed out", "browser_error": "Lava QR browser flow failed",
                   "provider_rejected": "Lava rejected payment preparation (API status 403)"}[reason]
        return None, {"error": message,
                      "error_code": reason, "elapsed_ms": elapsed_ms, "diagnostics": diagnostics}


async def close_lava_browser():
    global _resolver
    if _resolver is not None:
        await _resolver.close()
        _resolver = None
