"""Incident signatures: the small, structured fingerprint of an incident that memory stores and compares.

Only features are kept (which services were affected, which kinds of errors were seen, which dependency links
failed): never raw log lines, request payloads or other free text. ``redact`` removes anything that looks like a
secret or personal data from the short strings that are kept.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, Field

_SECRET_PATTERNS = [
    (re.compile(r"AIza[0-9A-Za-z_\-]{20,}"), "[redacted-key]"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"), "[redacted-key]"),
    (re.compile(r"(?i)\b(bearer|token|api[_-]?key|secret|password|passwd|authorization)\b\s*[:=]?\s*[^\s,;]{4,}"), r"\1=[redacted]"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "[redacted-email]"),
    (re.compile(r"\b[0-9a-fA-F]{32,}\b"), "[redacted-hex]"),
    (re.compile(r"\b\d{3}[ -]?\d{3}[ -]?\d{2}[ -]?\d{2,4}\b"), "[redacted-number]"),
]


def redact(text: str, limit: int = 200) -> str:
    """Remove secrets and personal data from a short string and cap its length."""
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text[:limit]


class Signature(BaseModel):
    affected: list[str] = Field(default_factory=list)
    error_kinds: list[str] = Field(default_factory=list)
    edges: list[str] = Field(default_factory=list, description="Failing dependency links, 'caller->callee'.")


def extract_signature(affected: list[str], evidence: list[dict[str, Any]]) -> Signature:
    kinds: set[str] = set()
    edges: set[str] = set()
    for e in evidence:
        kind, eid, summary = e.get("kind"), str(e.get("id", "")), str(e.get("summary", ""))
        refers = [str(r) for r in e.get("refers_to", [])]
        if kind == "log":
            parts = summary.split()
            if len(parts) >= 2:
                kinds.add(re.sub(r"[^a-z0-9_]", "", parts[1].lower()) or "log")
            if len(refers) >= 2:
                edges.add(f"{refers[0]}->{refers[1]}")
        elif kind == "metric":
            if eid.endswith(":error_rate"):
                kinds.add("http_5xx")
            elif eid.endswith(":p95_latency_s"):
                kinds.add("high_latency")
            elif ":dependency_up:" in eid:
                kinds.add("dependency_down")
                _, svc, _, dep = eid.split(":", 3)
                edges.add(f"{svc}->{dep}")
        elif kind == "trace" and "first error" in summary:
            kinds.add("trace_error")
        elif kind == "container" and eid.endswith(":oom_killed"):
            kinds.add("oom_killed")
        elif kind == "change" and eid.endswith(":deploy"):
            kinds.add("recent_deploy")
        if kind == "metric" and ":resource:" in eid:
            kinds.add("saturated_" + eid.rsplit(":", 1)[1])
    return Signature(affected=sorted(set(affected)), error_kinds=sorted(kinds), edges=sorted(edges))
