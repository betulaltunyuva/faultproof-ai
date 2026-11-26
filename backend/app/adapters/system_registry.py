"""Loads and validates system definitions from ``systems/*.yaml``."""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import ValidationError

from app.schemas.system import SystemConfig


class SystemConfigError(ValueError):
    pass


def load_system_file(path: Path) -> SystemConfig:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise SystemConfigError(f"{path.name}: invalid YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise SystemConfigError(f"{path.name}: expected a mapping at the top level")
    try:
        return SystemConfig.model_validate(raw)
    except ValidationError as exc:
        raise SystemConfigError(f"{path.name}: {exc}") from exc


class SystemRegistry:
    def __init__(self, systems: dict[str, SystemConfig]) -> None:
        self._systems = systems

    @classmethod
    def from_directory(cls, directory: Path) -> "SystemRegistry":
        systems: dict[str, SystemConfig] = {}
        for path in sorted(directory.glob("*.yaml")):
            config = load_system_file(path)
            if config.system_id in systems:
                raise SystemConfigError(f"{path.name}: duplicate system_id '{config.system_id}'")
            systems[config.system_id] = config
        return cls(systems)

    def all(self) -> list[SystemConfig]:
        return list(self._systems.values())

    def get(self, system_id: str) -> SystemConfig | None:
        return self._systems.get(system_id)
