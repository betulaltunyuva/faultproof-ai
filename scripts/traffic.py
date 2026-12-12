"""Continuous order traffic against the commerce gateway.

Health checks are not counted in Prometheus metrics, so error rates can only be measured
while real requests flow. Run this next to the demo stack.

Usage (repo root):
    backend\\.venv\\Scripts\\python.exe scripts\\traffic.py [--rate 5] [--workers 1] [--duration 0] [--url URL]

Stop with Ctrl+C (or set --duration seconds). With ``--workers N`` the rate is split over N
concurrent senders, so a slow service (latency experiments) does not throttle the request rate.
"""

from __future__ import annotations

import argparse
import collections
import json
import threading
import time

import httpx


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default="http://127.0.0.1:8100/checkout", help="order endpoint (POST)")
    parser.add_argument("--rate", type=float, default=5.0, help="requests per second (all workers together)")
    parser.add_argument("--workers", type=int, default=1, help="concurrent senders")
    parser.add_argument("--duration", type=float, default=0, help="seconds to run (0 = until Ctrl+C)")
    parser.add_argument("--json", default='{"sku": "demo-sku", "quantity": 1}', help="request body (JSON), for another system's endpoint")
    args = parser.parse_args()
    body = json.loads(args.json)

    interval = args.workers / args.rate  # each worker sends one request every `interval` seconds
    counts: collections.Counter[str] = collections.Counter()
    lock = threading.Lock()
    stop = threading.Event()
    started = time.monotonic()
    print(f"sending {args.rate:g} orders/s ({args.workers} worker(s)) to {args.url} (Ctrl+C to stop)", flush=True)

    def worker(offset: float) -> None:
        next_at = time.monotonic() + offset
        with httpx.Client(timeout=5.0) as client:
            while not stop.is_set() and (args.duration <= 0 or time.monotonic() - started < args.duration):
                try:
                    resp = client.post(args.url, json=body)
                    key = str(resp.status_code)
                except httpx.HTTPError as exc:
                    key = type(exc).__name__
                with lock:
                    counts[key] += 1
                # Never try to "catch up" after slow responses: that would send a burst.
                next_at = max(next_at + interval, time.monotonic())
                stop.wait(max(0.0, next_at - time.monotonic()))

    threads = [
        threading.Thread(target=worker, args=(i * interval / args.workers,), daemon=True) for i in range(args.workers)
    ]
    for t in threads:
        t.start()

    last_report = started
    try:
        while any(t.is_alive() for t in threads):
            time.sleep(0.5)
            now = time.monotonic()
            if now - last_report >= 5:
                with lock:
                    line = "  ".join(f"{k}={v}" for k, v in sorted(counts.items()))
                    counts.clear()
                print(f"[{now - started:6.0f}s] {line}", flush=True)
                last_report = now
    except KeyboardInterrupt:
        print("stopped", flush=True)
    finally:
        stop.set()


if __name__ == "__main__":
    main()
