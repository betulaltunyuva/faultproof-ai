"""The allow-list of lab scenarios: ``experiments/lab_scenarios/*.yaml`` plus the plain fault scenarios of phase 5.

Phase 5 files are only read (never changed). Their ``fault`` scenarios become lab scenarios; the
``safety_rejection`` / ``failed_recovery`` / ``control`` ones need a forced Planning agent or no fault at all,
so they are not offered in the lab.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import ValidationError

from app.chaos.models import LabFault, LabScenario
from app.experiments.scenarios import Scenario, ScenarioError, load_scenarios

_CATEGORY = {"stop_container": "service_crash", "chaos": "http_error"}


class CatalogError(ValueError):
    pass


def _from_phase5(scenario: Scenario) -> LabScenario:
    inject = scenario.inject
    if inject.type == "stop_container":
        fault = LabFault(type="stop_container", container=inject.container)
        category = "service_crash"
    else:
        fault = LabFault(
            type="chaos", service_url=inject.service_url, error_rate=inject.error_rate, latency_ms=inject.latency_ms
        )
        category = "latency" if inject.latency_ms and not inject.error_rate else "http_error"
    return LabScenario(
        id=scenario.id,
        title=scenario.title,
        description=scenario.description.strip(),
        category=category,  # type: ignore[arg-type]
        faults=[fault],
        root_causes=[scenario.ground_truth.root_cause],  # type: ignore[union-attr]
        source="phase5",
    )


def load_catalog(scenarios_dir: Path, lab_dir: Path) -> dict[str, LabScenario]:
    catalog: dict[str, LabScenario] = {}
    try:
        phase5 = load_scenarios(scenarios_dir) if scenarios_dir.is_dir() else {}
    except ScenarioError as exc:
        raise CatalogError(str(exc)) from exc
    for scenario in phase5.values():
        if scenario.kind == "fault":
            catalog[scenario.id] = _from_phase5(scenario)
    if lab_dir.is_dir():
        for path in sorted(lab_dir.glob("*.yaml")):
            try:
                lab = LabScenario.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
            except (yaml.YAMLError, ValidationError) as exc:
                raise CatalogError(f"{path.name}: {exc}") from exc
            if lab.id in catalog:
                raise CatalogError(f"{path.name}: duplicate scenario id '{lab.id}'")
            catalog[lab.id] = lab
    return catalog
