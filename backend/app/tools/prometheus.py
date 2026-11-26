"""Minimal Prometheus HTTP API client (instant queries only)."""

from __future__ import annotations

import math

import httpx


class PrometheusError(RuntimeError):
    pass


class PrometheusClient:
    def __init__(self, client: httpx.AsyncClient, base_url: str) -> None:
        self._client = client
        self._base_url = base_url.rstrip("/")

    async def query(self, promql: str) -> list[tuple[dict[str, str], float]]:
        """Run an instant query; returns ``(labels, value)`` pairs, dropping NaN/Inf samples."""
        try:
            resp = await self._client.get(f"{self._base_url}/api/v1/query", params={"query": promql})
            resp.raise_for_status()
            body = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise PrometheusError(f"prometheus query failed: {type(exc).__name__}") from exc
        if body.get("status") != "success":
            raise PrometheusError(f"prometheus returned status {body.get('status')!r}")

        samples: list[tuple[dict[str, str], float]] = []
        for item in body["data"]["result"]:
            value = float(item["value"][1])
            if math.isfinite(value):
                samples.append((item["metric"], value))
        return samples
