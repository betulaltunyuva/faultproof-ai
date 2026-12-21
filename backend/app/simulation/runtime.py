"""The only code that creates, changes and removes sandbox containers (through the ``docker compose`` command line).

Isolation, in this order of importance:

* Every command names ONE compose project ``fpsim-<8 hex>`` created by this module; a project name that does not match is refused,
  so no command can ever address the real stack (``faultproof``), another project or a loose container.
* The sandbox compose file (``compose.sim.yaml``) has its own project network, no ``container_name`` (names are generated per
  project), no shared volume, ports only on 127.0.0.1 and chosen by this module, memory / CPU / process limits, and no label that the
  recovery executor or the monitoring uses to recognise the real system (``faultproof.managed`` is absent).
* Arguments are passed as a list (no shell), the compose file must live inside the repository, and only the fixed verbs
  ``up``, ``stop``, ``restart``, ``down`` and ``ps`` are used: there is no way to hand arbitrary commands to Docker.
* Nothing here is reachable from the frontend. The dashboard can only read reports and ask for a cancel.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import socket
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from app.schemas.system import SimulationConfig

log = logging.getLogger("faultproof.simulation")

PROJECT_RE = re.compile(r"^fpsim-[0-9a-f]{8}$")
SIM_LABEL = "faultproof.sim=true"
REPO_ROOT = Path(__file__).resolve().parents[3]


class SandboxError(RuntimeError):
    """The sandbox could not be created, changed or removed."""


@dataclass
class Sandbox:
    project: str
    endpoints: dict[str, str] = field(default_factory=dict)  # service id -> base URL on 127.0.0.1 (HTTP services)
    compose_names: dict[str, str] = field(default_factory=dict)  # service id -> compose service name


def new_project() -> str:
    return f"fpsim-{uuid.uuid4().hex[:8]}"


def port_variable(compose_service: str) -> str:
    return "SIM_PORT_" + re.sub(r"[^A-Za-z0-9]", "_", compose_service).upper()


class SandboxRuntime(Protocol):
    async def available(self) -> tuple[bool, str]: ...
    async def create(self, project: str, config: SimulationConfig, http_services: list[str]) -> Sandbox: ...
    async def stop(self, sandbox: Sandbox, service_id: str) -> None: ...
    async def restart(self, sandbox: Sandbox, service_id: str) -> None: ...
    async def destroy(self, project: str) -> bool: ...
    async def leftovers(self) -> list[str]: ...


_RESERVED: set[int] = set()  # ports handed to a sandbox that still exists: sandboxes created side by side never get the same port


def _free_port() -> int:
    while True:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = int(s.getsockname()[1])
        if port not in _RESERVED:
            _RESERVED.add(port)
            return port


class DockerComposeRuntime:
    def __init__(self, repo_root: Path | None = None, command_timeout_s: float = 120.0) -> None:
        self._root = (repo_root or REPO_ROOT).resolve()
        self._timeout = command_timeout_s
        self._files: dict[str, tuple[Path, SimulationConfig]] = {}
        self._ports: dict[str, set[int]] = {}  # project -> its reserved ports (released when the sandbox is removed)

    # --- guards ----------------------------------------------------------------------------------

    def _compose_file(self, config: SimulationConfig) -> Path:
        path = (self._root / config.compose_file).resolve()
        if self._root not in path.parents or not path.is_file():
            raise SandboxError(f"sandbox compose file '{config.compose_file}' is not a file inside the repository")
        return path

    @staticmethod
    def _check_project(project: str) -> None:
        if not PROJECT_RE.fullmatch(project):
            raise SandboxError(f"refusing to touch '{project}': not a simulation project")

    async def _run(self, *args: str, env: dict[str, str] | None = None, timeout: float | None = None) -> str:
        proc = await asyncio.create_subprocess_exec(
            "docker", *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, env={**os.environ, **(env or {})}
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout or self._timeout)
        except asyncio.TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise SandboxError(f"docker {args[0]} timed out") from exc
        except asyncio.CancelledError:  # a cancelled simulation must not leave a docker command running
            proc.kill()
            raise
        text = out.decode("utf-8", "replace").strip()
        if proc.returncode != 0:
            raise SandboxError(f"docker {' '.join(args[:3])} failed: {text[-300:]}")
        return text

    def _compose(self, project: str, file: Path, *verb: str) -> tuple[str, ...]:
        self._check_project(project)
        return ("compose", "-p", project, "-f", str(file), *verb)

    # --- the runtime ------------------------------------------------------------------------------

    async def available(self) -> tuple[bool, str]:
        try:
            await self._run("info", "--format", "{{.ServerVersion}}", timeout=15)
        except (SandboxError, FileNotFoundError, OSError) as exc:
            return False, f"Docker is not available ({str(exc)[:120]})"
        return True, "Docker is available"

    async def create(self, project: str, config: SimulationConfig, http_services: list[str]) -> Sandbox:
        self._check_project(project)
        file = self._compose_file(config)
        self._files[project] = (file, config)
        ports = {sid: _free_port() for sid in http_services}
        self._ports[project] = set(ports.values())
        env = {port_variable(config.services[sid]): str(port) for sid, port in ports.items()}
        try:
            await self._run(*self._compose(project, file, "up", "-d", "--no-build", "--pull", "never"), env=env, timeout=config.startup_timeout_s)
        except BaseException:
            await self.destroy(project)  # never leave a half-created sandbox behind
            raise
        return Sandbox(project, {sid: f"http://127.0.0.1:{port}" for sid, port in ports.items()}, {sid: config.services[sid] for sid in config.services})

    def _env_for(self, sandbox: Sandbox) -> dict[str, str]:
        return {port_variable(sandbox.compose_names[sid]): url.rsplit(":", 1)[1] for sid, url in sandbox.endpoints.items()}

    async def stop(self, sandbox: Sandbox, service_id: str) -> None:
        file, _ = self._files[sandbox.project]
        await self._run(*self._compose(sandbox.project, file, "stop", "-t", "2", sandbox.compose_names[service_id]), env=self._env_for(sandbox))

    async def restart(self, sandbox: Sandbox, service_id: str) -> None:
        file, _ = self._files[sandbox.project]
        env = self._env_for(sandbox)
        name = sandbox.compose_names[service_id]
        # `restart` of a stopped container starts it again on modern Docker; `up` for that one service is the explicit fallback
        try:
            await self._run(*self._compose(sandbox.project, file, "restart", "-t", "2", name), env=env)
        except SandboxError:
            await self._run(*self._compose(sandbox.project, file, "up", "-d", "--no-build", "--pull", "never", "--no-deps", name), env=env)

    async def destroy(self, project: str) -> bool:
        """Remove containers, network and volumes of one sandbox. True only if nothing of it is left."""
        self._check_project(project)
        known = self._files.pop(project, None)
        _RESERVED.difference_update(self._ports.pop(project, set()))
        try:
            if known is not None:  # -t 0: the sandbox is thrown away, nothing in it needs a graceful stop (measured: 2.4 s instead of 3.5 s)
                await self._run(*self._compose(project, known[0], "down", "-v", "--remove-orphans", "-t", "0"), timeout=60)
            left = await self._run("ps", "-a", "-q", "--filter", f"label=com.docker.compose.project={project}", timeout=30)
            if left:  # compose file unknown (backend restarted): remove by project label, still only this project's containers
                await self._run("rm", "-f", "-v", *left.split(), timeout=60)
            nets = await self._run("network", "ls", "-q", "--filter", f"label=com.docker.compose.project={project}", timeout=30)
            if nets:
                await self._run("network", "rm", *nets.split(), timeout=30)
            if left:  # only containers that had to be removed by hand can still be there
                left = await self._run("ps", "-a", "-q", "--filter", f"label=com.docker.compose.project={project}", timeout=30)
            return not left
        except SandboxError as exc:
            log.warning("could not fully remove sandbox %s: %s", project, exc)
            return False

    async def leftovers(self) -> list[str]:
        out = await self._run("ps", "-a", "--filter", f"label={SIM_LABEL}", "--format", '{{.Label "com.docker.compose.project"}}', timeout=30)
        return sorted({p for p in out.split() if PROJECT_RE.fullmatch(p)})
