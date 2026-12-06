"""Explainable similarity of two failure profiles. A comparison of structure, NOT a probability that an action will work.

Each dimension answers 0..1, or None when either side does not know it. Unknown dimensions are left out and listed as missing: nothing is invented.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from app.crosssystem.profile import LEVELS, QUALITY, SCOPE_BUCKETS, FailureProfile
from app.schemas.system import SIMILARITY_DIMENSIONS

DEFAULT_WEIGHTS = {"cause_kind": 0.18, "symptoms": 0.17, "topology": 0.17, "affected_kinds": 0.10, "criticality": 0.08, "async_profile": 0.12, "data_loss": 0.10, "slo": 0.04, "evidence": 0.04}
assert set(DEFAULT_WEIGHTS) == set(SIMILARITY_DIMENSIONS)
NOTE = "A structural similarity of two failures (0-1). It is not a probability that the same action works here."


class Similarity(BaseModel):
    score: float = 0.0
    known: int = 0
    dimensions: dict[str, float] = Field(default_factory=dict)
    similar: list[str] = Field(default_factory=list)
    different: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    note: str = NOTE


def _jaccard(a: list[str], b: list[str]) -> float | None:
    sa, sb = set(a), set(b)
    return None if not sa or not sb else len(sa & sb) / len(sa | sb)


def _ordinal(a: str | None, b: str | None, scale: tuple[str, ...]) -> float | None:
    if a not in scale or b not in scale:
        return None
    return 1 - abs(scale.index(a) - scale.index(b)) / (len(scale) - 1)


def _eq(a: object, b: object) -> float | None:
    return None if a is None or b is None else float(a == b)


def _dims(a: FailureProfile, b: FailureProfile) -> dict[str, float | None]:
    topo = [x for x in (_eq(a.cause_leaf, b.cause_leaf), _ordinal(a.cause_dependents, b.cause_dependents, SCOPE_BUCKETS)) if x is not None]
    if a.queue_persistent is None and b.queue_persistent is None and a.cause_async_role is None and b.cause_async_role is None:
        asyn: float | None = None  # neither side is asynchronous: unknown, not "equal"
    elif (a.queue_persistent is None) != (b.queue_persistent is None):
        asyn = 0.0  # one side has a queue, the other does not
    else:
        parts = [float(a.cause_async_role == b.cause_async_role)] + ([float(a.queue_persistent == b.queue_persistent)] if a.queue_persistent is not None else [])
        asyn = sum(parts) / len(parts)
    return {
        "cause_kind": _eq(a.cause_kind, b.cause_kind), "symptoms": _jaccard(a.symptoms, b.symptoms), "topology": sum(topo) / len(topo) if topo else None,
        "affected_kinds": _jaccard(a.affected_kinds, b.affected_kinds), "criticality": _ordinal(a.cause_criticality, b.cause_criticality, LEVELS), "async_profile": asyn,
        "data_loss": _eq(a.data_loss_risk, b.data_loss_risk), "slo": _eq(a.slo_breached, b.slo_breached), "evidence": _ordinal(a.evidence_quality, b.evidence_quality, QUALITY),
    }


def compare(a: FailureProfile, b: FailureProfile, weights: dict[str, float] | None = None) -> Similarity:
    w = {**DEFAULT_WEIGHTS, **(weights or {})}
    dims = _dims(a, b)
    out = Similarity()
    total = 0.0
    for name, v in dims.items():
        if v is None or w.get(name, 0) <= 0:
            if v is None:
                out.missing.append(name)
            continue
        out.known += 1
        out.dimensions[name] = round(v, 3)
        total += w[name]
        out.score += w[name] * v
        (out.similar if v >= 0.75 else out.different).append(f"{name} ({v:.2f})")
    out.score = round(out.score / total, 3) if total else 0.0
    return out
