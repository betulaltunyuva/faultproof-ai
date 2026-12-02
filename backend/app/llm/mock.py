"""Deterministic stand-in for an LLM, driven by simple rules over the payload.

It lets the whole agent flow be developed and tested without any API. It is NOT a diagnosis
engine: it ranks candidates from the dependency analysis and picks evidence that mentions them.
"""

from __future__ import annotations

import json
from typing import Any

from app.llm.base import LLMError, LLMProvider

MAX_EVIDENCE_PER_CANDIDATE = 6
MAX_METRICS_PER_CANDIDATE = 2


class MockProvider(LLMProvider):
    name = "mock"
    is_live = False

    async def complete(self, task: str, instructions: str, payload: dict[str, Any]) -> str:
        if task == "diagnosis":
            return json.dumps(self._diagnosis(payload))
        if task == "planning":
            return json.dumps(self._planning(payload))
        raise LLMError(f"mock provider does not know task {task!r}")

    @staticmethod
    def _diagnosis(payload: dict[str, Any]) -> dict[str, Any]:
        analysis = payload["dependency_analysis"]
        evidence = payload["evidence"]
        affected = analysis["affected_services"]
        origins = analysis["origin_candidates"]

        candidates = []
        confidence = 0.8
        for origin in origins:
            related = [e for e in evidence if origin in e["refers_to"]]
            # Mix both kinds: metrics first (few), then the newest logs.
            metrics = [e["id"] for e in related if e["kind"] == "metric"][:MAX_METRICS_PER_CANDIDATE]
            logs = [e["id"] for e in related if e["kind"] == "log"][: MAX_EVIDENCE_PER_CANDIDATE - len(metrics)]
            ids = logs + metrics
            if not ids:
                continue
            dependents = [s for s in analysis["dependents"].get(origin, []) if s in affected]
            if not candidates:
                reason = (
                    f"'{origin}' is the deepest component every affected service ({', '.join(affected)}) "
                    f"depends on, and {len(ids)} evidence item(s) point at it."
                )
            else:
                reason = (
                    f"'{origin}' may be failing on its own; that would also explain errors in "
                    f"{', '.join(dependents) or 'its dependants'}."
                )
            candidates.append(
                {"service": origin, "reason": reason, "evidence_ids": ids, "confidence": round(confidence, 2)}
            )
            confidence = max(confidence / 2, 0.05)

        has_traces = any(e.get("kind") == "trace" for e in evidence)
        uncertainties = (
            ["Traces show where errors were raised, not why: their order is not proof of cause."]
            if has_traces
            else ["No distributed traces: propagation is inferred from the dependency graph only."]
        )
        uncertainties += [
            f"No logs available for '{s}'; evidence about it is indirect." for s in payload.get("services_without_logs", [])
        ]
        uncertainties += list(payload.get("collection_notes", []))
        if len(candidates) > 1:
            names = " and ".join(c["service"] for c in candidates[:2])
            uncertainties.append(f"The evidence cannot fully distinguish between {names}.")
        return {"candidates": candidates, "uncertainties": uncertainties}

    @staticmethod
    def _planning(payload: dict[str, Any]) -> dict[str, Any]:
        containers = {s["id"]: s.get("container") for s in payload["services"]}
        top = payload["root_cause_candidates"][0]
        container = containers.get(top["service"])
        cited = set(top["evidence_ids"])
        chaos = any(
            e["id"] in cited and ("injected_fault" in e["summary"] or "chaos_enabled" in e["summary"])
            for e in payload["evidence"]
        )

        options: list[dict[str, Any]] = []
        if container:
            rollback = {
                "type": "rollback_config",
                "target": container,
                "rationale": (
                    f"Evidence shows fault injection / test configuration active on '{top['service']}'; "
                    "reverting it removes the cause."
                ),
            }
            restart = {
                "type": "restart",
                "target": container,
                "rationale": f"Restarting '{top['service']}' clears a stopped or stuck process, the top root-cause candidate.",
            }
            options += [rollback, restart] if chaos else [restart]
        options.append(
            {
                "type": "no_action",
                "target": None,
                "rationale": "Avoid automatic intervention and leave the incident to a human operator.",
            }
        )
        return {"options": options}


def deterministic_diagnosis(payload: dict[str, Any]) -> dict[str, Any]:
    """Rule-based, read-only ranking from the dependency analysis: what Diagnosis falls back to when the model is down.

    It is not a model: it only follows the dependency graph and the evidence that mentions each origin.
    """
    return MockProvider._diagnosis(payload)
