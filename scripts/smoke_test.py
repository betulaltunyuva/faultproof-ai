"""End-to-end smoke test for the running demo stack.

Usage (from the repo root, with ``docker compose up -d`` running):
    backend\\.venv\\Scripts\\python.exe scripts\\smoke_test.py
"""

from __future__ import annotations

import sys
import time

import httpx

CHECKS = [
    ("gateway health", "http://127.0.0.1:8100/health", 200),
    ("order health", "http://127.0.0.1:8101/health", 200),
    ("inventory health (redis)", "http://127.0.0.1:8102/health", 200),
    ("checkout through all services", "http://127.0.0.1:8100/checkout-test", 200),
    ("gateway metrics", "http://127.0.0.1:8100/metrics", 200),
    ("inventory logs", "http://127.0.0.1:8102/logs?limit=5", 200),
    ("prometheus ready", "http://127.0.0.1:9090/-/ready", 200),
]


def wait_for_gateway(client: httpx.Client, timeout_s: float = 30.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            if client.get("http://127.0.0.1:8100/health").status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(1)


def prometheus_targets_up(client: httpx.Client, timeout_s: float = 20.0) -> tuple[bool, str]:
    deadline = time.monotonic() + timeout_s
    summary = ""
    while time.monotonic() < deadline:
        data = client.get("http://127.0.0.1:9090/api/v1/targets").json()
        targets = data["data"]["activeTargets"]
        summary = ", ".join(f"{t['labels'].get('service')}={t['health']}" for t in targets)
        if targets and all(t["health"] == "up" for t in targets):
            return True, summary
        time.sleep(2)
    return False, summary


def main() -> int:
    failures = 0
    with httpx.Client(timeout=5.0) as client:
        wait_for_gateway(client)
        for name, url, expected in CHECKS:
            try:
                resp = client.get(url)
                ok = resp.status_code == expected
                info = f"HTTP {resp.status_code}"
            except httpx.HTTPError as exc:
                ok, info = False, type(exc).__name__
            failures += not ok
            print(f"[{'PASS' if ok else 'FAIL'}] {name:<32} {info}")

        try:
            ok, summary = prometheus_targets_up(client)
        except httpx.HTTPError as exc:
            ok, summary = False, type(exc).__name__
        failures += not ok
        print(f"[{'PASS' if ok else 'FAIL'}] {'prometheus scraping services':<32} {summary}")

    print("\nAll checks passed." if not failures else f"\n{failures} check(s) failed.")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
