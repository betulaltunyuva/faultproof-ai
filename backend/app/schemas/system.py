"""Schemas for system definitions (``systems/*.yaml``) and health status."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, HttpUrl, model_validator

ActionType = Literal["restart"]
ServiceKind = Literal["http", "datastore", "worker"]
HealthState = Literal["healthy", "unhealthy", "unreachable", "unknown"]


class ServiceConfig(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]*$")
    kind: ServiceKind = "http"
    container: str | None = None
    base_url: HttpUrl | None = None
    health_url: HttpUrl | None = None
    logs_url: HttpUrl | None = None
    dependencies: list[str] = Field(default_factory=list)
    allowed_actions: list[ActionType] = Field(default_factory=list)


class VerificationConfig(BaseModel):
    endpoint: HttpUrl
    expected_status: int = 200


class SystemConfig(BaseModel):
    system_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]*$")
    name: str
    description: str = ""
    prometheus_url: HttpUrl | None = None
    services: list[ServiceConfig] = Field(min_length=1)
    verification: VerificationConfig

    @model_validator(mode="after")
    def _check_graph(self) -> "SystemConfig":
        ids = [s.id for s in self.services]
        duplicates = {i for i in ids if ids.count(i) > 1}
        if duplicates:
            raise ValueError(f"duplicate service ids: {sorted(duplicates)}")

        known = set(ids)
        for svc in self.services:
            unknown = set(svc.dependencies) - known
            if unknown:
                raise ValueError(f"service '{svc.id}' depends on unknown services: {sorted(unknown)}")
            if svc.id in svc.dependencies:
                raise ValueError(f"service '{svc.id}' depends on itself")

        cycle = _find_cycle({s.id: s.dependencies for s in self.services})
        if cycle:
            raise ValueError(f"dependency cycle: {' -> '.join(cycle)}")
        return self

    def service(self, service_id: str) -> ServiceConfig | None:
        return next((s for s in self.services if s.id == service_id), None)


def _find_cycle(graph: dict[str, list[str]]) -> list[str] | None:
    visiting: set[str] = set()
    done: set[str] = set()
    path: list[str] = []

    def visit(node: str) -> list[str] | None:
        if node in done:
            return None
        if node in visiting:
            return path[path.index(node):] + [node]
        visiting.add(node)
        path.append(node)
        for dep in graph.get(node, []):
            found = visit(dep)
            if found:
                return found
        path.pop()
        visiting.discard(node)
        done.add(node)
        return None

    for start in graph:
        found = visit(start)
        if found:
            return found
    return None


class ServiceHealth(BaseModel):
    service_id: str
    state: HealthState
    http_status: int | None = None
    latency_ms: float | None = None
    detail: str | None = None


class SystemStatus(BaseModel):
    system_id: str
    checked_at: str
    services: list[ServiceHealth]
    verification_ok: bool | None = None
    verification_status: int | None = None
