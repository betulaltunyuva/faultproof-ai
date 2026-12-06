"""Small, explainable statistics (no model training, no external libraries): median/MAD baseline, EWMA, Theil-Sen slope, rank trend, excursions."""

from __future__ import annotations

import math
from statistics import median


def robust_baseline(values: list[float], floor: float = 0.0) -> tuple[float, float]:
    """(median, robust scale = 1.4826 * MAD) - not moved by a few outliers. ``floor`` keeps the scale from collapsing on a flat series."""
    m = median(values)
    mad = median(abs(v - m) for v in values)
    return m, max(1.4826 * mad, floor)


def ewma(values: list[float], alpha: float = 0.4) -> list[float]:
    out: list[float] = []
    for v in values:
        out.append(v if not out else alpha * v + (1 - alpha) * out[-1])
    return out


def theil_sen(ts: list[float], vs: list[float]) -> tuple[float, float]:
    """(slope per second, intercept at ts[0]) - the median of all pairwise slopes; robust against outliers."""
    slopes = [(vs[j] - vs[i]) / (ts[j] - ts[i]) for i in range(len(ts)) for j in range(i + 1, len(ts)) if ts[j] != ts[i]]
    if not slopes:
        return 0.0, vs[0] if vs else 0.0
    slope = median(slopes)
    intercept = median(v - slope * (t - ts[0]) for t, v in zip(ts, vs))
    return slope, intercept


def kendall_tau(vs: list[float]) -> float:
    """Mann-Kendall style rank correlation of the values with time: +1 steadily rising, -1 steadily falling, ~0 no trend."""
    n = len(vs)
    if n < 3:
        return 0.0
    s = 0
    for i in range(n - 1):
        for j in range(i + 1, n):
            s += (vs[j] > vs[i]) - (vs[j] < vs[i])
    return s / (n * (n - 1) / 2)


def persistence(smoothed: list[float], sign: int) -> float:
    """Share of the steps of the (smoothed) series that move in the direction ``sign`` (flat steps are ignored)."""
    steps = [b - a for a, b in zip(smoothed, smoothed[1:]) if b != a]
    if not steps:
        return 0.0
    return sum(1 for d in steps if (d > 0) == (sign > 0)) / len(steps)


def residual_std(ts: list[float], vs: list[float], slope: float, intercept: float) -> float:
    if len(ts) < 3:
        return 0.0
    res = [v - (intercept + slope * (t - ts[0])) for t, v in zip(ts, vs)]
    mu = sum(res) / len(res)
    return math.sqrt(sum((r - mu) ** 2 for r in res) / (len(res) - 1))


def excursions(flags: list[bool]) -> list[tuple[int, int]]:
    """(start, end) index pairs (end inclusive) of the runs of True."""
    runs: list[tuple[int, int]] = []
    start: int | None = None
    for i, f in enumerate(flags):
        if f and start is None:
            start = i
        elif not f and start is not None:
            runs.append((start, i - 1))
            start = None
    if start is not None:
        runs.append((start, len(flags) - 1))
    return runs
