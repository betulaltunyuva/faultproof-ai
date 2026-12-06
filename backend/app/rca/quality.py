"""Evidence quality: how much a hypothesis' evidence is really worth, as a measurable score with fixed decision thresholds.

What it deliberately does:
* Evidence is counted per INDEPENDENT SOURCE family, not per record: five records read from the same service log are one source
  (``log:<service>``), all Prometheus series of one service are one source, a health probe is one source, traces are one source.
  Repeated identical lines add nothing.
* A model's confidence is not an input. It is a claim; the report says so (``model_claim_used: false``).
* Memory of earlier incidents and the outcome of a recovery action are priors / interpretations, never observations of the fault: listed, not counted.
* Contradicting evidence lowers the score; missing evidence is listed (and caps nothing silently).

Score (0..1) = 0.40 independence + 0.25 trust + 0.20 freshness + 0.15 directness - contradictions (0.15 each, at most 0.30).
Verdict, with the thresholds that are configurable per system (``analysis.quality_sufficient`` / ``quality_weak``):
  sufficient    score >= quality_sufficient AND (>= 2 independent sources OR one direct, platform-measured source)
  weak          score >= quality_weak
  insufficient  anything below: the diagnosis may rank it, but must not present it as established (INCONCLUSIVE).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Literal

from app.rca.temporal import parse_timestamp
from app.schemas.analysis import Evidence

W_INDEPENDENCE, W_TRUST, W_FRESHNESS, W_DIRECT = 0.40, 0.25, 0.20, 0.15
PENALTY_CONTRADICTION, PENALTY_CAP = 0.15, 0.30
TRUST_VALUE = {"measured": 1.0, "untrusted": 0.6, "prior_unverified": 0.2}
FRESH_S = 300.0  # a dated record is current if it is at most this much older than the incident
MAX_FAMILIES = 3  # three independent sources are as good as it gets; more adds no certainty
SUFFICIENT, WEAK = 0.55, 0.30

Verdict = Literal["sufficient", "weak", "insufficient"]


def source_family(e: Evidence) -> str | None:
    """The independent source this evidence comes from; ``None`` for memory and recovery feedback (a prior / an outcome, not an observation of the fault)."""
    if e.kind in ("memory", "feedback"):
        return None
    if e.kind == "log":
        return f"log:{e.service}"
    if e.kind == "metric":
        return f"{(e.origin or 'prometheus').split(':')[0]}:{e.service}"  # all series of one service from one backend
    if e.kind == "probe":
        return f"probe:{e.service}"
    if e.kind == "trace":
        return "trace"
    return f"{e.kind}:{e.service}"


@dataclass
class EvidenceQuality:
    service: str
    score: float
    verdict: Verdict
    independent_sources: int
    source_families: list[str]
    items: int  # evidence records cited
    duplicates: int  # records that add nothing (same source family beyond the first, or same text)
    trust: float
    freshness: float | None  # None: nothing is dated
    undated: int
    direct: bool
    supporting: list[str] = field(default_factory=list)
    contradicting: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    priors: list[str] = field(default_factory=list)  # remembered from other incidents: listed, not counted
    reasons: list[str] = field(default_factory=list)
    model_claim_used: bool = False

    def as_dict(self) -> dict[str, object]:
        d = dict(self.__dict__)
        d["thresholds"] = {"sufficient": SUFFICIENT, "weak": WEAK}
        return d


def assess_quality(
    service: str,
    supporting_ids: Iterable[str],
    contradicting: list[str],
    missing: list[str],
    by_id: dict[str, Evidence],
    direct_ids: set[str],
    reference: datetime | None = None,
    sufficient: float = SUFFICIENT,
    weak: float = WEAK,
) -> EvidenceQuality:
    reference = reference or datetime.now(timezone.utc)
    cited = [by_id[i] for i in dict.fromkeys(supporting_ids) if i in by_id]
    priors = [e.id for e in cited if e.kind in ("memory", "feedback")]
    observed = [e for e in cited if e.kind not in ("memory", "feedback")]
    families: dict[str, list[Evidence]] = {}
    seen_text: set[tuple[str, str]] = set()
    duplicates = 0
    for e in observed:
        key = (e.service, e.summary)
        fam = source_family(e) or "memory"
        if key in seen_text:
            duplicates += 1
            continue
        seen_text.add(key)
        if fam in families:
            duplicates += 1  # a second record from a source that is already counted
        families.setdefault(fam, []).append(e)
    n = len(families)
    independence = min(n, MAX_FAMILIES) / MAX_FAMILIES
    # trust: the best item of each family (a family is as good as its best record), averaged over the families
    trust = sum(max(TRUST_VALUE.get(e.trust, 0.5) for e in items) for items in families.values()) / n if n else 0.0
    # freshness: live measurements (metrics, probes) are current by definition; dated records are compared with the incident
    dated = fresh = undated = 0
    for e in observed:
        if e.kind in ("metric", "probe") and e.observed_at is None:
            dated += 1
            fresh += 1
        elif e.observed_at is not None:
            at, _ = parse_timestamp(e.observed_at, reference + timedelta(days=1))
            if at is None:
                undated += 1
            else:
                dated += 1
                fresh += 1 if at >= reference - timedelta(seconds=FRESH_S) else 0
        else:
            undated += 1
    freshness = (fresh / dated) if dated else None
    direct = any(e.id in direct_ids for e in observed)
    penalty = min(PENALTY_CAP, PENALTY_CONTRADICTION * len(contradicting))
    score = W_INDEPENDENCE * independence + W_TRUST * trust + W_FRESHNESS * (freshness if freshness is not None else 0.5) + W_DIRECT * (1.0 if direct else 0.0) - penalty
    score = round(max(0.0, min(1.0, score)), 3)
    measured_direct = direct and any(e.id in direct_ids and e.trust == "measured" for e in observed)
    if score >= sufficient and (n >= 2 or measured_direct):
        verdict: Verdict = "sufficient"
    elif score >= weak:
        verdict = "weak"
    else:
        verdict = "insufficient"
    reasons = [f"{n} independent source(s): {sorted(families) or 'none'}"]
    if duplicates:
        reasons.append(f"{duplicates} record(s) come from a source that is already counted or repeat another record: they add nothing")
    if priors:
        reasons.append("remembered from an earlier incident or derived from a recovery outcome: listed, not counted as evidence of the cause")
    if not direct:
        reasons.append("nothing measured says the service itself is at fault (only indirect evidence)")
    if freshness is None:
        reasons.append("no evidence is dated: freshness unknown")
    elif freshness < 1:
        reasons.append(f"{round((1 - freshness) * 100)}% of the dated evidence is older than {int(FRESH_S)} s before the incident")
    if contradicting:
        reasons.append(f"{len(contradicting)} contradicting finding(s) lower the score")
    return EvidenceQuality(
        service=service, score=score, verdict=verdict, independent_sources=n, source_families=sorted(families), items=len(cited), duplicates=duplicates,
        trust=round(trust, 3), freshness=None if freshness is None else round(freshness, 3), undated=undated, direct=direct,
        supporting=[e.id for e in cited], contradicting=list(contradicting), missing=list(missing), priors=priors, reasons=reasons,
    )


def direct_evidence_ids(evidence: list[Evidence], since: datetime | None = None) -> set[str]:
    """Evidence that says the SERVICE ITSELF is at fault, not merely that something near it fails: its own non-routine error, a failed health
    probe, a measured async condition, or a caller's ``dependency_up`` reporting it down."""
    from app.agents.fault_analysis import own_origin  # noqa: PLC0415 - fault_analysis is a higher layer

    ids: set[str] = set()
    for service in {e.service for e in evidence}:
        ids |= set(own_origin(service, evidence, since))
    ids |= {e.id for e in evidence if ":dependency_up:" in e.id}
    ids |= {e.id for e in evidence if e.kind == "probe" and e.id.endswith(":health") and "HTTP 200" not in e.summary}
    return ids
