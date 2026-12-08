"""The executor's own allow-list, read from ``systems/*.yaml``.

It deliberately does not import anything from the backend: the executor must stay able to refuse
a request even if every agent in the backend is wrong or compromised.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

MANAGED_LABEL = "faultproof.managed"


@dataclass(frozen=True)
class AllowedContainer:
    system_id: str
    service_id: str
    actions: frozenset[str]
    base_url: str | None  # where the service's /chaos endpoint lives (for rollback_config)
    release_url: str | None = None  # the service's own release endpoint (for rollback_deployment): the ONLY thing that action calls


class Policy:
    def __init__(self, containers: dict[str, AllowedContainer]) -> None:
        self._containers = containers

    @classmethod
    def from_directory(cls, directory: Path) -> "Policy":
        containers: dict[str, AllowedContainer] = {}
        for path in sorted(directory.glob("*.yaml")):
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            for service in data.get("services", []):
                container = service.get("container")
                if not container:
                    continue
                containers[container] = AllowedContainer(
                    system_id=data["system_id"],
                    service_id=service["id"],
                    actions=frozenset(service.get("allowed_actions", [])),
                    base_url=(str(service["base_url"]).rstrip("/") if service.get("base_url") else None),
                    release_url=(str(service["release_url"]).rstrip("/") if service.get("release_url") else None),
                )
        return cls(containers)

    def lookup(self, container: str) -> AllowedContainer | None:
        return self._containers.get(container)

    def containers(self) -> list[str]:
        return sorted(self._containers)
