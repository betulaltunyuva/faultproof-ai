"""Pure SLO evaluation over Prometheus window statistics. No service name appears here: targets and dependencies come from the system YAML.

A verdict is only given when there is enough traffic: ``no_traffic`` and ``insufficient_data`` are NOT successes (and not breaches).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.schemas.system import SystemConfig
from app.tools.prometheus import PrometheusClient

SloState = Literal["ok", "breach", "no_traffic", "insufficient_data"]


@dataclass
class WindowStats:
    requests: float | None = None
    errors: float = 0.0
    p50: float | None = None
    p95: float | None = None
    p99: float | None = None


class Breach(BaseModel):
    kind: Literal["availability", "error_rate", "latency_p95", "latency_p99"]
    observed: float
    target: float
    text: str


class ServiceSlo(BaseModel):
    service: str
    state: SloState
    requests: float = 0.0
    errors: float = 0.0
    availability: float | None = None
    error_rate: float | None = None
    p50_s: float | None = None
    p95_s: float | None = None
    p99_s: float | None = None
    targets: dict[str, float | int | None] = Field(default_factory=dict)
    breaches: list[Breach] = Field(default_factory=list)
    budget_consumed: float | None = Field(None, description="Share of the error budget used in the budget window (1.0 = used up; can exceed 1).")
    burn_rate: float | None = Field(None, description="How many times faster than 'sustainable' the budget burns right now (1.0 = exactly on budget).")
    cause: Literal["own", "dependency"] | None = Field(None, description="'dependency': a dependency of this service breaches as well, so the breach is probably inherited.")
    inherited_from: list[str] = Field(default_factory=list)
    note: str = ""

    def summary(self) -> str:
        if self.state != "breach":
            return f"{self.service}: {self.state.replace('_', ' ')}"
        text = "; ".join(b.text for b in self.breaches)
        extra = f" (probably inherited from {', '.join(self.inherited_from)})" if self.inherited_from else ""
        budget = f"; error budget {self.budget_consumed:.0%} used" if self.budget_consumed is not None else ""
        return f"SLO breach of '{self.service}': {text}{budget}{extra}"


class SloReport(BaseModel):
    system_id: str
    evaluated_at: str
    window: str
    overall: Literal["ok", "breach", "no_data"]
    services: list[ServiceSlo]

    @property
    def breached(self) -> list[str]:
        return [s.service for s in self.services if s.state == "breach"]

    def get(self, service: str) -> ServiceSlo | None:
        return next((s for s in self.services if s.service == service), None)


async def collect_window(prometheus: PrometheusClient, window: str) -> dict[str, WindowStats]:
    """requests, 5xx and p50/p95/p99 per service over ``window`` (raises PrometheusError)."""

    def quantile(q: float) -> str:
        return f"histogram_quantile({q}, sum by (service, le) (rate(http_request_duration_seconds_bucket[{window}])))"

    queries = {
        "requests": f"sum by (service) (increase(http_requests_total[{window}]))",
        "errors": f'sum by (service) (increase(http_requests_total{{status=~"5.."}}[{window}]))',
        "p50": quantile(0.5),
        "p95": quantile(0.95),
        "p99": quantile(0.99),
    }
    results = {name: await prometheus.query(q) for name, q in queries.items()}
    stats: dict[str, WindowStats] = {}
    for name, rows in results.items():
        for labels, value in rows:
            service = labels.get("service")
            if not service:
                continue
            s = stats.setdefault(service, WindowStats())
            if name == "requests":
                s.requests = value
            elif name == "errors":
                s.errors = value
            else:
                setattr(s, name, value)
    return stats


def _transitive_dependencies(system: SystemConfig, service_id: str) -> list[str]:
    seen: list[str] = []
    stack = list(system.service(service_id).dependencies) if system.service(service_id) else []
    while stack:
        d = stack.pop()
        if d in seen:
            continue
        seen.append(d)
        svc = system.service(d)
        if svc:
            stack.extend(svc.dependencies)
    return seen


def evaluate_slo(
    system: SystemConfig,
    window: dict[str, WindowStats],
    budget: dict[str, WindowStats] | None = None,
    window_name: str = "",
    dependencies_down: list[tuple[str, str]] | None = None,
) -> SloReport:
    """Verdict per service. ``budget``: the same statistics over the (longer) error-budget window."""
    services: list[ServiceSlo] = []
    for svc in system.services:
        targets = system.slo_targets(svc.id)
        stats = window.get(svc.id)
        if targets is None or stats is None or stats.requests is None:
            if targets is not None and svc.kind != "datastore":
                services.append(ServiceSlo(service=svc.id, state="no_traffic", note="no request was counted in the window"))
            continue
        max_err = targets.max_error_rate if targets.max_error_rate is not None else round(1.0 - targets.availability, 6)
        tdict: dict[str, float | int | None] = {"availability": targets.availability, "max_error_rate": max_err, "p95_latency_s": targets.p95_latency_s, "p99_latency_s": targets.p99_latency_s, "min_requests": targets.min_requests}
        if stats.requests <= 0:
            services.append(ServiceSlo(service=svc.id, state="no_traffic", targets=tdict, note="no requests in the window: nothing can be said (this is not a success)"))
            continue
        error_rate = stats.errors / stats.requests
        item = ServiceSlo(
            service=svc.id, state="ok", requests=stats.requests, errors=stats.errors, availability=1.0 - error_rate, error_rate=error_rate,
            p50_s=stats.p50, p95_s=stats.p95, p99_s=stats.p99, targets=tdict,
        )
        if stats.requests < targets.min_requests:
            item.state, item.note = "insufficient_data", f"only {stats.requests:.0f} request(s) in the window, {targets.min_requests} needed for a verdict"
            services.append(item)
            continue
        if error_rate > max_err:
            item.breaches.append(Breach(kind="error_rate", observed=error_rate, target=max_err, text=f"error rate {error_rate:.1%} > {max_err:.1%}"))
        if item.availability < targets.availability and not any(b.kind == "error_rate" for b in item.breaches):
            item.breaches.append(Breach(kind="availability", observed=item.availability, target=targets.availability, text=f"availability {item.availability:.2%} < {targets.availability:.2%}"))
        if targets.p95_latency_s is not None and stats.p95 is not None and stats.p95 > targets.p95_latency_s:
            item.breaches.append(Breach(kind="latency_p95", observed=stats.p95, target=targets.p95_latency_s, text=f"p95 {stats.p95:.2f}s > {targets.p95_latency_s:.2f}s"))
        if targets.p99_latency_s is not None and stats.p99 is not None and stats.p99 > targets.p99_latency_s:
            item.breaches.append(Breach(kind="latency_p99", observed=stats.p99, target=targets.p99_latency_s, text=f"p99 {stats.p99:.2f}s > {targets.p99_latency_s:.2f}s"))
        if item.breaches:
            item.state = "breach"
        allowed = 1.0 - targets.availability
        if allowed > 0:
            basis = (budget or {}).get(svc.id)
            if basis is not None and basis.requests:
                item.budget_consumed = (basis.errors / basis.requests) / allowed
            else:
                item.budget_consumed = error_rate / allowed
            item.burn_rate = error_rate / allowed
        services.append(item)

    breached = {s.service for s in services if s.state == "breach"}
    down = {d for _, d in (dependencies_down or [])}
    for item in services:
        if item.state == "breach":
            upstream = [d for d in _transitive_dependencies(system, item.service) if d in breached or d in down]
            item.inherited_from = upstream
            item.cause = "dependency" if upstream else "own"
    judged = [s for s in services if s.state in ("ok", "breach")]
    overall = "breach" if breached else ("ok" if judged else "no_data")
    return SloReport(system_id=system.system_id, evaluated_at=datetime.now(timezone.utc).isoformat(timespec="milliseconds"), window=window_name, overall=overall, services=services)


def slo_findings(report: SloReport, confirmed: set[str]) -> dict[str, list[str]]:
    """Monitoring findings: only CONFIRMED breaches (a one-evaluation blip never raises an alarm)."""
    return {s.service: [s.summary()] for s in report.services if s.state == "breach" and s.service in confirmed}


def slo_evidence_text(item: ServiceSlo) -> str:
    return item.summary()


def report_dict(report: SloReport) -> dict[str, Any]:
    return report.model_dump(mode="json")
