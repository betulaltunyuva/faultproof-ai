"""Continuous order traffic against the commerce gateway.

Health checks are not counted in Prometheus metrics, so error rates can only be measured
while real requests flow. Run this next to the demo stack.

Usage (repo root):
    backend\\.venv\\Scripts\\python.exe scripts\\traffic.py [--rate 5] [--duration 0] [--url URL]

Stop with Ctrl+C (or set --duration seconds).
"""

from __future__ import annotations

import argparse
import collections
import time

import httpx


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default="http://127.0.0.1:8100/checkout", help="order endpoint (POST)")
    parser.add_argument("--rate", type=float, default=5.0, help="requests per second")
    parser.add_argument("--duration", type=float, default=0, help="seconds to run (0 = until Ctrl+C)")
    args = parser.parse_args()

    interval = 1.0 / args.rate
    counts: collections.Counter[str] = collections.Counter()
    started = last_report = time.monotonic()
    next_at = started
    print(f"sending {args.rate:g} orders/s to {args.url} (Ctrl+C to stop)", flush=True)

    with httpx.Client(timeout=5.0) as client:
        try:
            while args.duration <= 0 or time.monotonic() - started < args.duration:
                try:
                    resp = client.post(args.url, json={"sku": "demo-sku", "quantity": 1})
                    counts[str(resp.status_code)] += 1
                except httpx.HTTPError as exc:
                    counts[type(exc).__name__] += 1

                now = time.monotonic()
                if now - last_report >= 5:
                    print(f"[{now - started:6.0f}s] " + "  ".join(f"{k}={v}" for k, v in sorted(counts.items())), flush=True)
                    counts.clear()
                    last_report = now

                # Never try to "catch up" after slow responses: that would send a burst.
                next_at = max(next_at + interval, time.monotonic())
                time.sleep(max(0.0, next_at - time.monotonic()))
        except KeyboardInterrupt:
            print("stopped", flush=True)


if __name__ == "__main__":
    main()
