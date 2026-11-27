"""Dependency graph analysis (NetworkX)."""

from __future__ import annotations

from app.schemas.system import SystemConfig
from app.tools.dependency_graph import (
    analyze,
    build_dependency_graph,
    common_dependencies,
    dependencies_of,
    dependents_of,
    origin_candidates,
    propagation_paths,
)


def make_system(services: list[dict]) -> SystemConfig:
    return SystemConfig.model_validate(
        {"system_id": "g", "name": "G", "services": services, "verification": {"endpoint": "http://x.test/"}}
    )


# gateway -> order -> inventory -> redis, plus an unrelated "billing" -> redis
CHAIN = make_system(
    [
        {"id": "gateway", "dependencies": ["order"]},
        {"id": "order", "dependencies": ["inventory"]},
        {"id": "inventory", "dependencies": ["redis"]},
        {"id": "billing", "dependencies": ["redis"]},
        {"id": "redis", "kind": "datastore"},
    ]
)
GRAPH = build_dependency_graph(CHAIN)


def test_dependencies_and_dependents_are_transitive() -> None:
    assert dependencies_of(GRAPH, "gateway") == {"order", "inventory", "redis"}
    assert dependents_of(GRAPH, "redis") == {"gateway", "order", "inventory", "billing"}
    assert dependents_of(GRAPH, "gateway") == set()


def test_common_dependencies_are_ordered_deepest_first() -> None:
    assert common_dependencies(GRAPH, ["gateway", "order", "inventory"]) == ["redis", "inventory"]
    assert common_dependencies(GRAPH, []) == []


def test_origin_is_the_shared_dependency() -> None:
    assert origin_candidates(GRAPH, ["gateway", "order", "inventory"])[0] == "redis"
    assert origin_candidates(GRAPH, ["gateway", "billing"]) == ["redis"]


def test_independent_failures_have_no_shared_origin() -> None:
    isolated = build_dependency_graph(make_system([{"id": "a"}, {"id": "b"}]))
    assert common_dependencies(isolated, ["a", "b"]) == []
    assert origin_candidates(isolated, ["a", "b"]) == ["a", "b"]


def test_propagation_paths() -> None:
    paths = propagation_paths(GRAPH, "redis", ["gateway", "inventory", "billing"])
    assert paths == {
        "gateway": ["gateway", "order", "inventory", "redis"],
        "inventory": ["inventory", "redis"],
        "billing": ["billing", "redis"],
    }
    assert propagation_paths(GRAPH, "order", ["billing"]) == {}  # a failure in order cannot reach billing


def test_analyze_summary_is_json_friendly() -> None:
    summary = analyze(GRAPH, ["gateway", "order", "inventory", "unknown-service"])
    assert summary["affected_services"] == ["gateway", "order", "inventory"]
    assert summary["origin_candidates"] == ["redis", "inventory"]
    assert summary["propagation_paths"]["redis"]["order"] == ["order", "inventory", "redis"]
    assert summary["dependents"]["redis"] == ["billing", "gateway", "inventory", "order"]
