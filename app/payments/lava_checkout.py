"""Resolve Lava checkout links through the normal browser flow.

A shared Chromium process avoids startup on every order. Cookies/pages are
isolated per invoice. The first valid NSPK URL from the checkout response or DOM
wins; images, fonts and unrelated third-party requests are not needed.
"""
import asyncio
import time
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

from app.core.config import get_settings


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


@dataclass(frozen=True)
class LavaQrResult:
    url: str
    elapsed_ms: int
    source: str


class LavaCheckoutResolver:
    def __init__(self, *, channel=None, headed=False, concurrency=3):
        self.channel = channel
        self.headed = headed
        self._browser = None
        self._playwright = None
        self._start_lock = asyncio.Lock()
        self._slots = asyncio.Semaphore(concurrency)

    async def _get_browser(self):
        async with self._start_lock:
            if self._browser is None or not self._browser.is_connected():
                from playwright.async_api import async_playwright
                if self._playwright is None:
                    self._playwright = await async_playwright().start()
                self._browser = await self._playwright.chromium.launch(channel=self.channel, headless=not self.headed)
            return self._browser

    async def resolve(self, value: str, *, timeout=20) -> LavaQrResult:
        target = sbp_page_url(value)
        started = time.perf_counter()
        # Bound queueing, browser startup, navigation and QR generation together.
        async with asyncio.timeout(timeout):
            async with self._slots:
                browser = await self._get_browser()
                context = await browser.new_context(locale="ru-RU", service_workers="block")
                tasks = set()
                try:
                    async def filter_request(route):
                        url = urlsplit(route.request.url)
                        if (url.scheme != "https" or url.netloc not in {"pay.lava.ru", "a.lava.ru"}
                                or route.request.resource_type in {"image", "media", "font"}):
                            await route.abort()
                        else:
                            await route.continue_()

                    await context.route("**/*", filter_request)
                    page = await context.new_page()
                    found = asyncio.get_running_loop().create_future()

                    async def read_response(response):
                        parsed = urlsplit(response.url)
                        if (parsed.netloc != "a.lava.ru" or not parsed.path.startswith("/api/v1/finance/pay-form/")
                                or response.status != 200):
                            return
                        try:
                            url = _response_qr(await response.json())
                        except Exception:
                            return
                        if url and not found.done():
                            found.set_result((url, "response"))

                    def response_received(response):
                        task = asyncio.create_task(read_response(response))
                        tasks.add(task)
                        task.add_done_callback(tasks.discard)

                    page.on("response", response_received)
                    await page.goto(target, wait_until="domcontentloaded", timeout=timeout * 1000)

                    async def read_dom():
                        link = page.locator('a[href^="https://qr.nspk.ru/"]').first
                        await link.wait_for(state="attached", timeout=timeout * 1000)
                        url = direct_nspk_url(await link.get_attribute("href"))
                        if url and not found.done():
                            found.set_result((url, "dom"))

                    dom_task = asyncio.create_task(read_dom())
                    tasks.add(dom_task)
                    url, source = await found
                    return LavaQrResult(url, max(0, round((time.perf_counter() - started) * 1000)), source)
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
    try:
        result = await _resolver.resolve(value, timeout=settings.lava_qr_timeout_seconds)
        return result.url, {"elapsed_ms": result.elapsed_ms, "source": result.source}
    except Exception:
        # The checkout URL and browser exception can contain payment tokens.
        return None, {"error": "Lava checkout did not provide a direct NSPK QR within the time limit"}


async def close_lava_browser():
    global _resolver
    if _resolver is not None:
        await _resolver.close()
        _resolver = None
