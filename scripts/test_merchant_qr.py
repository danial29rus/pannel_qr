#!/usr/bin/env python3
"""Create an unpaid QR invoice through POST /api/v1/transactions/qr.

Standard library only. Prompts for the selected panel project's Auth token.
Does not open the QR, confirm payment or poll provider status.
"""
import argparse
from decimal import Decimal, InvalidOperation
import getpass
import http.client
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid


DEFAULT_URL = "https://panel.24nova-ai.ru/api/v1/transactions/qr"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # A redirect must never forward the project's Bearer token elsewhere.
        return None


def create_qr(url: str, amount: int, merchant_id: str, token: str, timeout: int) -> tuple[dict, float]:
    body = json.dumps({
        "amount": str(amount), "currency": "RUB", "merchant_transaction_id": merchant_id,
        "description": "Тест единого endpoint QR · Nova/Lava",
    }, ensure_ascii=False, separators=(",", ":")).encode()
    request = urllib.request.Request(url, data=body, method="POST", headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept": "application/json",
    })
    started = time.perf_counter()
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as exc:
        message = exc.read(8000).decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {message}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError(f"Request failed: {exc}") from exc
    except (OSError, http.client.HTTPException) as exc:
        # A reset/disconnect can happen after the server accepted the order.
        # Keep the UUID retry hint in main(), and never retry with a new UUID.
        raise RuntimeError("Connection interrupted before a complete response; the order may already exist") from exc
    except (ValueError, UnicodeError) as exc:
        raise RuntimeError("Server did not return valid JSON") from exc
    elapsed = time.perf_counter() - started
    if not isinstance(payload, dict):
        raise RuntimeError("Server returned a non-object JSON response")
    return payload, elapsed


def validate_payment(payload: dict, merchant_id: str, amount: int) -> str:
    if payload.get("merchant_transaction_id") != merchant_id:
        raise ValueError("Server returned a different merchant_transaction_id")
    try:
        returned_amount = Decimal(str(payload.get("amount")))
    except InvalidOperation as exc:
        raise ValueError("Server returned an invalid amount") from exc
    if not returned_amount.is_finite() or returned_amount != amount or payload.get("currency") != "RUB":
        raise ValueError("Server returned a different amount or currency")
    url = payload.get("payment_url")
    parsed = urllib.parse.urlsplit(url) if isinstance(url, str) else None
    if not parsed or parsed.scheme != "https" or parsed.netloc != "qr.nspk.ru" or not parsed.path.strip("/"):
        raise ValueError("Server did not return a direct NSPK QR URL; inspect the payment trace")
    return url


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--amount-rub", type=int, default=100)
    parser.add_argument("--merchant-transaction-id", help="Reuse the printed UUID after a timeout")
    parser.add_argument("--request-timeout-seconds", type=int, default=180)
    args = parser.parse_args()
    parsed = urllib.parse.urlsplit(args.url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or not parsed.path.endswith("/transactions/qr")):
        parser.error("--url must be an HTTPS .../transactions/qr URL without credentials or query")
    if not 100 <= args.amount_rub <= 500_000 or args.request_timeout_seconds < 1:
        parser.error("amount must be 100..500000 RUB; timeout must be positive")
    try:
        merchant_id = str(uuid.UUID(args.merchant_transaction_id)) if args.merchant_transaction_id else str(uuid.uuid4())
    except ValueError:
        parser.error("--merchant-transaction-id must be a UUID")
    token = getpass.getpass("Panel project Auth token (not the store token): ").strip()
    if not token or not token.isascii() or any(char.isspace() for char in token):
        parser.error("Enter the project's ASCII Auth token without whitespace")
    print(f"Merchant transaction UUID: {merchant_id}", flush=True)
    print(f"POST {args.url}", flush=True)
    try:
        payment, elapsed = create_qr(args.url, args.amount_rub, merchant_id, token, args.request_timeout_seconds)
        qr_url = validate_payment(payment, merchant_id, args.amount_rub)
    except (RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        print(f"After a lost response, retry with --merchant-transaction-id {merchant_id}", file=sys.stderr)
        return 1
    print(f"Panel payment ID: {payment.get('id')}")
    if payment.get("qr_source"):
        print(f"QR source: {payment['qr_source']}")
    print(f"Amount: {payment['amount']} {payment['currency']}")
    print(f"Partner HTTP create time: {elapsed:.3f} s")
    duration = payment.get("qr_acquisition_ms")
    print(f"Panel QR acquisition time: {duration / 1000:.3f} s" if isinstance(duration, (int, float)) else "Panel QR acquisition time: not measured; check deployed version")
    timings = payment.get("qr_timings_ms") or {}
    for key, label in (
        ("panel_before_provider_ms", "Panel routing/auth/queue"),
        ("provider_total_ms", "Provider work including retries"),
        ("provider_api_ms", "Store API / create invoice (last attempt)"),
        ("qr_extraction_ms", "QR extraction (last attempt)"),
        ("browser_queue_ms", "  Browser queue"),
        ("browser_startup_ms", "  Browser startup"),
        ("browser_context_ms", "  Browser context"),
        ("checkout_navigation_ms", "  Checkout page navigation"),
        ("checkout_wait_ms", "  Checkout QR wait"),
        ("qr_ready_ms", "  First ready QR from checkout start"),
        ("lava_info_ms", "    Lava invoice info"),
        ("lava_step_one_ms", "    Lava step one"),
        ("lava_step_two_ms", "    Lava step two"),
    ):
        value = timings.get(key)
        if isinstance(value, (int, float)):
            print(f"{label}: {value / 1000:.3f} s")
    print(f"QR URL: {qr_url}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
