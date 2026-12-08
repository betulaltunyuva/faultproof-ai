"""The only 'tools' the platform can ever carry out, with validated parameters and allow-lists.

The language model has NO tool access at all: it returns JSON text that is parsed and validated, nothing more. The only things that can
change the real system are the three actions below, and only through ``ActionGate`` -> recovery executor (which checks the allow-list again).
There is no shell, no file access, no free Docker command and no URL fetch anywhere in this list.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.schemas.system import SystemConfig

CONTAINER_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$"


class ToolRejected(ValueError):
    """The requested tool call is not allowed. The message says which rule refused it."""


class ToolParams(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    target: str = Field(pattern=CONTAINER_PATTERN)


class RestartParams(ToolParams):
    """Restart one managed container of the system."""


class RollbackConfigParams(ToolParams):
    """Reset the test / fault-injection configuration of one managed service."""


class RollbackDeploymentParams(ToolParams):
    """Activate the previous release of one managed service (its own release endpoint; no image or container is replaced)."""


TOOLS: dict[str, type[ToolParams]] = {"restart": RestartParams, "rollback_config": RollbackConfigParams, "rollback_deployment": RollbackDeploymentParams}


def validate_tool_call(system: SystemConfig, name: str, params: dict[str, object]) -> ToolParams:
    """Pydantic-validate the parameters, then apply the system's allow-lists. Raises ``ToolRejected``; never executes anything."""
    model = TOOLS.get(name)
    if model is None:
        raise ToolRejected(f"'{name}' is not a tool this platform can carry out (allowed: {sorted(TOOLS)})")
    try:
        parsed = model.model_validate(params)
    except ValidationError as exc:
        raise ToolRejected(f"parameters of '{name}' are invalid: {exc.errors()[0]['msg']}") from exc
    service = next((s for s in system.services if s.container == parsed.target), None)
    if service is None:
        raise ToolRejected(f"'{parsed.target}' is not a container of any service of '{system.system_id}'")
    if service.id in system.safety.protected_services:
        raise ToolRejected(f"service '{service.id}' is protected")
    if name not in system.safety.allowed_action_types:
        raise ToolRejected(f"'{name}' is not in safety.allowed_action_types")
    if name not in service.allowed_actions:
        raise ToolRejected(f"'{name}' is not in allowed_actions of service '{service.id}'")
    return parsed


def _origin(url: str) -> tuple[str, str, int] | None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        return None
    return parts.scheme, parts.hostname.lower(), parts.port or (443 if parts.scheme == "https" else 80)


def allowed_origins(system: SystemConfig) -> set[tuple[str, str, int]]:
    urls: list[str] = [str(system.verification.endpoint)]
    for s in system.services:
        urls += [str(u) for u in (s.base_url, s.health_url, s.logs_url, s.release_url) if u]
    urls += [str(u) for u in (system.prometheus_url, system.tracing.jaeger_url if system.tracing else None) if u]
    return {o for u in urls if (o := _origin(u))}


def validate_target_url(system: SystemConfig, url: str) -> str:
    """A URL or address supplied from outside is trusted only if its origin is one the system definition lists (no userinfo, no other host or port)."""
    origin = _origin(url)
    if origin is None:
        raise ToolRejected("not a plain http(s) URL")
    if origin not in allowed_origins(system):
        raise ToolRejected(f"{origin[1]}:{origin[2]} is not a target of system '{system.system_id}'")
    return url
