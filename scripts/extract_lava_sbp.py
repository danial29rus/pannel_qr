#!/usr/bin/env python3
"""Load a Lava invoice in a browser and print its direct NSPK payment URL.

Setup: pip install -e .
       python -m playwright install chromium
Usage: python scripts/extract_lava_sbp.py 'https://pay.lava.ru/invoice/UUID'
Use --channel chrome to use an installed Google Chrome, or --headed to show it.
"""

import argparse
import asyncio
import sys
import json
from pathlib import Path
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.payments.lava_checkout import LavaCheckoutResolver


async def run(args):
    resolver = LavaCheckoutResolver(channel=args.channel, headed=args.headed)
    results = []
    try:
        for attempt in range(1, args.benchmark + 1):
            started = time.perf_counter()
            try:
                result = await resolver.resolve(args.url, timeout=args.timeout)
                results.append({"attempt": attempt, "qr_url": result.url,
                                "elapsed_ms": result.elapsed_ms, "source": result.source,
                                "timings_ms": result.timings_ms, "static_cache_hits": result.static_cache_hits,
                                "static_cache_misses": result.static_cache_misses, "response_stage": result.response_stage,
                                "response_http_status": result.response_http_status})
            except TimeoutError:
                results.append({"attempt": attempt, "elapsed_ms": round((time.perf_counter() - started) * 1000),
                                "error": "Lava did not display a direct NSPK link before timeout"})
        if args.benchmark > 1:
            print(json.dumps(results, ensure_ascii=False, indent=2))
        elif "qr_url" in results[0]:
            print(results[0]["qr_url"])
            print(f"QR acquired in {results[0]['elapsed_ms']} ms ({results[0]['source']})", file=sys.stderr)
        else:
            print(results[0]["error"], file=sys.stderr)
        return 0 if all("qr_url" in item for item in results) else 1
    finally:
        await resolver.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", help="Lava invoice URL")
    parser.add_argument("--headed", action="store_true", help="Show the browser window")
    parser.add_argument("--channel", choices=["chrome", "msedge", "chromium"])
    parser.add_argument("--timeout", type=float, default=30, help="Page/QR timeout in seconds")
    parser.add_argument("--benchmark", type=int, default=1, help="Repeat on the same invoice to compare cold and warm browser (1–10)")
    args = parser.parse_args()
    if not 1 <= args.benchmark <= 10:
        parser.error("--benchmark must be between 1 and 10")
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    try:
        return asyncio.run(run(args))
    except ImportError:
        print("Install project dependencies: .venv/bin/python -m pip install -e .", file=sys.stderr)
        return 1
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
