"""Service dependency analysis (NetworkX) used by the Diagnosis Agent.

Edges point from a service to what it depends on: ``gateway -> order -> inventory -> redis``.
A failure in a service shows up in everything that (transitively) depends on it.
"""

from __future__ import annotations

from typing import Any

import networkx as nx

from app.schemas.system import SystemConfig


def build_dependency_graph(system: SystemConfig) -> nx.DiGraph:
    graph = nx.DiGraph()
    for svc in system.services:
        graph.add_node(svc.id)
    for svc in system.services:
        for dep in svc.dependencies:
            graph.add_edge(svc.id, dep)
    return graph


def dependencies_of(graph: nx.DiGraph, service: str) -> set[str]:
    """Everything ``service`` depends on, directly or transitively."""
    return set(nx.descendants(graph, service))


def dependents_of(graph: nx.DiGraph, service: str) -> set[str]:
    """Everything that depends on ``service``, directly or transitively (who feels its failure)."""
    return set(nx.ancestors(graph, service))


def common_dependencies(graph: nx.DiGraph, services: list[str]) -> list[str]:
    """Nodes that every given service is, or depends on (transitively).

    Ordered from the deepest (fewest dependencies of its own) upwards.
    """
    if not services:
        return []
    shared = set.intersection(*({s} | dependencies_of(graph, s) for s in services))
    return _deepest_first(graph, shared)


def origin_candidates(graph: nx.DiGraph, affected: list[str]) -> list[str]:
    """Where a failure could have started so that it explains every affected service.

    A node qualifies when all affected services are that node or depend on it. If no single node
    explains all of them, each affected service is its own candidate (independent failures).
    """
    shared = common_dependencies(graph, affected)
    return shared or _deepest_first(graph, set(affected))


def propagation_paths(graph: nx.DiGraph, origin: str, affected: list[str]) -> dict[str, list[str]]:
    """For each affected service, the dependency chain through which a failure at ``origin`` reaches it."""
    paths: dict[str, list[str]] = {}
    for service in affected:
        if service == origin:
            paths[service] = [origin]
        elif nx.has_path(graph, service, origin):
            paths[service] = nx.shortest_path(graph, service, origin)
    return paths


def analyze(graph: nx.DiGraph, affected: list[str]) -> dict[str, Any]:
    """JSON-friendly summary handed to the Diagnosis Agent / LLM."""
    affected = [s for s in affected if s in graph]
    origins = origin_candidates(graph, affected)
    return {
        "affected_services": affected,
        "common_dependencies": common_dependencies(graph, affected),
        "origin_candidates": origins,
        "propagation_paths": {o: propagation_paths(graph, o, affected) for o in origins},
        "dependencies": {s: sorted(dependencies_of(graph, s)) for s in affected},
        "dependents": {o: sorted(dependents_of(graph, o)) for o in origins},
    }


def _deepest_first(graph: nx.DiGraph, nodes: set[str]) -> list[str]:
    return sorted(nodes, key=lambda n: (len(dependencies_of(graph, n)), n))
