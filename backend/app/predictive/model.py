"""Data model of the predictive layer. An early warning is a PREDICTION about telemetry, never a recorded failure: it has its own statuses and its own table."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

RiskLevel = Literal["LOW", "MEDIUM", "HIGH", "UNKNOWN"]
WarningStatus = Literal["PREDICTIVE_WARNING", "CONFIRMED_ANOMALY", "ACTUAL_INCIDENT", "RESOLVED_WARNING", "EXPIRED", "UNKNOWN"]
Outcome = Literal["pending", "materialized", "not_materialized", "not_evaluable"]
QualityState = Literal["ok", "missing", "insufficient", "stale", "gappy", "warming_up"]
Direction = Literal["up_bad", "down_bad"]
ACTIVE_STATUSES = ("PREDICTIVE_WARNING", "CONFIRMED_ANOMALY", "UNKNOWN")
LEVEL_ORDER = {"UNKNOWN": -1, "LOW": 0, "MEDIUM": 1, "HIGH": 2}

DISCLAIMER = ("An early warning is a risk indication computed from measured trends. It is not a probability of failure, not a time of failure and not an incident; "
              "no recovery action is taken because of it.")


class DataQuality(BaseModel):
    state: QualityState
    samples: int = 0
    expected: int = 0
    coverage: float | None = None
    newest_age_s: float | None = None
    max_gap_s: float | None = None
    future_points_ignored: int = 0
    detail: str = ""

    @property
    def usable(self) -> bool:
        return self.state == "ok"


class Point(BaseModel):
    t: float  # unix seconds (the Prometheus timestamp, kept as measured)
    v: float


class Series(BaseModel):
    service: str
    metric: str
    unit: str = ""
    direction: Direction = "up_bad"
    threshold: float | None = None
    points: list[Point] = Field(default_factory=list)
    note: str = ""  # why it is empty ("not exported by this system", the query error, ...)


class Baseline(BaseModel):
    median: float
    scale: float  # robust spread (1.4826 * MAD, floored)
    samples: int
    from_t: float
    to_t: float


class Trend(BaseModel):
    slope_per_min: float  # Theil-Sen slope
    tau: float  # Mann-Kendall style rank correlation, -1..1
    persistence: float  # share of smoothed steps that move in the direction of the slope
    rel_change: float  # fitted change over the window as a share of the baseline level
    window_s: float
    linear: bool = True
    linearity_note: str = ""


class Projection(BaseModel):
    horizon_min: float
    value: float | None = None  # central linear extrapolation
    low: float | None = None
    high: float | None = None
    may_reach_threshold: bool | None = None  # central estimate crosses the threshold inside the horizon
    could_reach_threshold: bool | None = None  # the pessimistic band does
    supported: bool = True
    reason: str = ""  # why a horizon was not forecast


class Forecast(BaseModel):
    made_at: float  # only data up to this time was used
    method: str = "Theil-Sen linear extrapolation of the recent trend"
    fitted_samples: int
    fitted_span_s: float
    projections: list[Projection] = Field(default_factory=list)
    limits: list[str] = Field(default_factory=list)


class RiskFactor(BaseModel):
    name: str
    value: float  # 0..1 contribution before weighting
    note: str


class Signal(BaseModel):
    """One metric of one service, judged."""

    service: str
    metric: str
    label: str
    unit: str = ""
    direction: Direction = "up_bad"
    kind: str = ""  # what kind of degradation (rising_latency, queue_growth, ...) when a risk exists
    quality: DataQuality
    current: float | None = None  # smoothed (EWMA) current value
    latest: float | None = None  # last raw sample
    latest_t: float | None = None
    threshold: float | None = None
    proximity: float | None = None  # current / threshold (up_bad) - share of the limit already used
    baseline: Baseline | None = None
    deviation: float | None = None  # robust z-score of the current value against the baseline
    trend: Trend | None = None
    onset_t: float | None = None  # when the deviation began
    transient: bool = False  # a short burst that has not lasted long enough
    repeated_blips: int = 0
    degrading: bool = False  # a degradation is visible in the measurements (trend, level or repeated blips)
    observed_breach: bool = False  # the threshold is crossed right now (already a fact, not a forecast)
    risk: RiskLevel = "UNKNOWN"
    risk_index: float | None = None  # heuristic 0..1 ranking value. NOT a probability.
    factors: list[RiskFactor] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    forecast: Forecast | None = None
    last_samples: list[Point] = Field(default_factory=list)


class ReasoningGroup(BaseModel):
    kind: Literal["single_service", "dependency_propagation", "multiple_independent", "same_metric_multiple_services", "correlation_only", "queue_worker"]
    services: list[str]
    metrics: list[str] = Field(default_factory=list)
    summary: str
    origin_candidates: list[str] = Field(default_factory=list)
    possible_impact: list[str] = Field(default_factory=list)  # services that MAY feel it (a prediction, never recorded as failed)
    corroborated: bool = False


class ServiceRisk(BaseModel):
    service: str
    kind: str = ""
    criticality: str = "medium"
    level: RiskLevel = "UNKNOWN"
    risk_index: float | None = None
    signals: list[Signal] = Field(default_factory=list)
    summary: str = ""
    data_quality: str = "missing"  # worst usable state among its signals
    in_open_incident: bool = False
    slo_risk: dict[str, Any] | None = None
    possible_dependency_impact: list[str] = Field(default_factory=list)


class Assessment(BaseModel):
    system_id: str
    at: float
    as_of: str
    services: list[ServiceRisk]
    groups: list[ReasoningGroup] = Field(default_factory=list)
    unavailable: str | None = None  # Prometheus not reachable / no Prometheus: nothing is judged
    suggestions: list[str] = Field(default_factory=list)  # read-only, human-readable next steps; never executable actions
    disclaimer: str = DISCLAIMER

    def service(self, service_id: str) -> ServiceRisk | None:
        return next((s for s in self.services if s.service == service_id), None)
