"""Prometheus metric collection shared by the Monitoring and Diagnosis agents."""

from __future__ import annotations

from dataclasses import dataclass, field

from app.tools.prometheus import PrometheusClient, PrometheusError


@dataclass
class MetricsSnapshot:
    requests: dict[str, float] = field(default_factory=dict)      # service -> requests in window
    errors_5xx: dict[str, float] = field(default_factory=dict)    # service -> 5xx responses in window
    p95_latency_s: dict[str, float] = field(default_factory=dict)
    dependencies_down: list[tuple[str, str]] = field(default_factory=list)  # (service, dependency)


def request_queries(window: str) -> dict[str, str]:
    """PromQL of the per-service request signals over ``window`` (instant or range). Shared with the anomaly detector, so training and scoring see the same numbers."""
    return {
        "requests": f"sum by (service) (increase(http_requests_total[{window}]))",
        "errors": f'sum by (service) (increase(http_requests_total{{status=~"5.."}}[{window}]))',
        "p95": (
            "histogram_quantile(0.95, sum by (service, le) "
            f"(rate(http_request_duration_seconds_bucket[{window}])))"
        ),
    }


async def collect_metrics(prometheus: PrometheusClient, window: str) -> MetricsSnapshot:
    """Query request counts, 5xx counts, p95 latency and failed dependencies. Raises PrometheusError."""
    queries = {**request_queries(window), "deps": "dependency_up == 0"}
    results = {name: await prometheus.query(q) for name, q in queries.items()}
    return MetricsSnapshot(
        requests={m["service"]: v for m, v in results["requests"] if "service" in m},
        errors_5xx={m["service"]: v for m, v in results["errors"] if "service" in m},
        p95_latency_s={m["service"]: v for m, v in results["p95"] if "service" in m},
        dependencies_down=[
            (m["service"], m["dependency"]) for m, _ in results["deps"] if "service" in m and "dependency" in m
        ],
    )


__all__ = ["MetricsSnapshot", "PrometheusError", "collect_metrics", "request_queries"]
