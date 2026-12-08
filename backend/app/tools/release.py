"""Read-only release information of a service, and the question "was the release we would go back to ever healthy?".

Nothing here changes a service. The release endpoint (``release_url`` of a service in ``systems/*.yaml``) answers
``{current, previous, history[{version, activated_at, deactivated_at}], activated_at}``; the health of an earlier release is MEASURED from the
request metrics of the period it was active, never assumed from the fact that it came first.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from app.schemas.system import ServiceConfig, SystemConfig
from app.tools.prometheus import PrometheusClient, PrometheusError


@dataclass
class ReleasePeriod:
    version: str
    activated_at: datetime
    deactivated_at: datetime | None  # None: still active
    reason: str | None = None  # "deploy", "rollback", "initial" (as the service reports it)


@dataclass
class ReleaseInfo:
    service: str
    current: str
    previous: str | None
    activated_at: datetime
    history: list[ReleasePeriod] = field(default_factory=list)


def _time(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def parse_release(service: str, doc: Any) -> ReleaseInfo | None:
    """None when the document is not a release document (the service answers something else)."""
    if not isinstance(doc, dict) or not isinstance(doc.get("current"), str):
        return None
    activated = _time(doc.get("activated_at"))
    if activated is None:
        return None
    history: list[ReleasePeriod] = []
    for item in doc.get("history") or []:
        start = _time(item.get("activated_at")) if isinstance(item, dict) else None
        if start is None or not isinstance(item.get("version"), str):
            continue
        history.append(ReleasePeriod(item["version"], start, _time(item.get("deactivated_at")), item.get("reason") if isinstance(item.get("reason"), str) else None))
    previous = doc.get("previous")
    return ReleaseInfo(service, doc["current"], previous if isinstance(previous, str) and previous else None, activated, history)


async def read_release(http: httpx.AsyncClient, service: ServiceConfig) -> ReleaseInfo | None:
    """GET <release_url>. None if the service has no release endpoint or it cannot be read (the caller says "unknown", never guesses)."""
    if service.release_url is None:
        return None
    try:
        resp = await http.get(str(service.release_url).rstrip("/"))
        resp.raise_for_status()
        return parse_release(service.id, resp.json())
    except (httpx.HTTPError, ValueError):
        return None


@dataclass
class VersionHealth:
    """What the request metrics say about one earlier release of one service."""

    version: str
    state: str  # healthy | unhealthy | unknown
    requests: float = 0.0
    error_rate: float | None = None
    seconds: float = 0.0
    detail: str = ""


async def version_health(
    prom: PrometheusClient, system: SystemConfig, info: ReleaseInfo, version: str, now: datetime | None = None,
) -> VersionHealth:
    """Was ``version`` of this service serving traffic WITHOUT errors while it was active? (Only closed periods count: the failing one is the current one.)

    healthy   = in the periods it was active it served at least ``monitoring.min_requests`` requests and its 5xx share stayed below
                ``monitoring.error_rate_threshold``;
    unhealthy = it served enough requests and the 5xx share was at or above that threshold;
    unknown   = too few requests (or no metrics): there is NO verified healthy period, which Safety treats as "not safe to go back to".
    """
    mon = system.monitoring
    min_requests = mon.min_requests if mon else 5
    threshold = mon.error_rate_threshold if mon else 0.2
    now = now or datetime.now(timezone.utc)
    periods = [p for p in info.history if p.version == version and p.deactivated_at is not None and p.deactivated_at > p.activated_at]
    if not periods:
        return VersionHealth(version, "unknown", detail=f"release {version} has no closed period in the history")
    total = errors = seconds = 0.0
    for p in periods[-5:]:  # the latest periods are the relevant ones; Prometheus keeps a limited history
        length = max(1, int((p.deactivated_at - p.activated_at).total_seconds()))  # type: ignore[operator]
        age = (now - p.deactivated_at).total_seconds()  # type: ignore[operator]
        if age < 0:
            continue
        window = f"{length}s"
        try:
            req = await prom.query(f'sum(increase(http_requests_total{{service="{info.service}"}}[{window}] offset {int(age)}s))')
            err = await prom.query(f'sum(increase(http_requests_total{{service="{info.service}",status=~"5.."}}[{window}] offset {int(age)}s))')
        except PrometheusError as exc:
            return VersionHealth(version, "unknown", detail=f"request metrics could not be read ({exc})")
        total += req[0][1] if req else 0.0
        errors += err[0][1] if err else 0.0
        seconds += length
    if total < min_requests:
        return VersionHealth(version, "unknown", total, None, seconds, f"release {version} served only {total:.0f} request(s) while it was active (needs {min_requests}): no verified healthy period")
    rate = errors / total
    if rate >= threshold:
        # The whole period counts every 5xx, including those caused by ANOTHER component's outage while this release was active (a
        # stopped datastore makes every caller fail). So it is also asked: did Monitoring's own health test ever pass for this release,
        # i.e. a window of `monitoring.window` with at least `min_requests` requests and a 5xx share below the threshold?
        best = await _best_window(prom, system, info.service, periods[-5:], min_requests, now)
        if best is not None and best < threshold:
            return VersionHealth(
                version, "healthy", total, rate, seconds,
                f"release {version} failed {rate:.0%} of {total:.0f} requests over its whole period (an outage of another component is counted there too), "
                f"but it passed the monitoring health test while it was active (best {mon.window if mon else '30s'} window: {best:.1%} errors)",
            )
        return VersionHealth(version, "unhealthy", total, rate, seconds, f"release {version} failed {rate:.0%} of {total:.0f} requests while it was active")
    return VersionHealth(version, "healthy", total, rate, seconds, f"release {version} served {total:.0f} requests with {rate:.1%} errors while it was active")


async def _best_window(prom: PrometheusClient, system: SystemConfig, service: str, periods: list[ReleasePeriod], min_requests: int, now: datetime) -> float | None:
    """Lowest 5xx share of any monitoring window (with enough requests) inside the given periods; None when there is no such window."""
    window = system.monitoring.window if system.monitoring else "30s"
    promql = (
        f'(sum(increase(http_requests_total{{service="{service}",status=~"5.."}}[{window}])) or vector(0))'
        f' / (sum(increase(http_requests_total{{service="{service}"}}[{window}])) >= {min_requests})'
    )
    best: float | None = None
    for p in periods:
        end = p.deactivated_at or now
        start = max(p.activated_at, end - timedelta(hours=1))  # the last hour before it was replaced is the relevant part (and bounds the query)
        if (end - start).total_seconds() < 15:
            continue
        try:
            series = await prom.query_range(promql, start.timestamp(), end.timestamp(), 15)
        except PrometheusError:
            return None
        for _, points in series:
            for _, value in points:
                best = value if best is None else min(best, value)
    return best
