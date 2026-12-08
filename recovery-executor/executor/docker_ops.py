"""The only code in the project that talks to Docker (through the Python Docker SDK)."""

from __future__ import annotations

from typing import Protocol


class DockerError(RuntimeError):
    """Docker could not be reached or refused the operation."""


class DockerOps(Protocol):
    def labels(self, container: str) -> dict[str, str] | None:
        """Labels of the container, or None if it does not exist."""

    def restart(self, container: str, timeout_s: int = 10) -> str:
        """Restart the container; returns its status afterwards (e.g. ``running``)."""

    # Optional read-only capabilities (the executor asks with getattr): ``status(container)`` and ``exit_state(container)``.


class DockerSdkOps:
    """Real implementation. The Docker connection is opened lazily, on first use."""

    def __init__(self) -> None:
        self._client = None

    def _docker(self):  # type: ignore[no-untyped-def]
        import docker  # imported here so tests and the rest of the code do not need the SDK

        if self._client is None:
            try:
                self._client = docker.from_env()
            except docker.errors.DockerException as exc:
                raise DockerError(f"cannot connect to Docker: {exc}") from exc
        return docker

    def labels(self, container: str) -> dict[str, str] | None:
        docker = self._docker()
        try:
            return dict(self._client.containers.get(container).labels or {})  # type: ignore[union-attr]
        except docker.errors.NotFound:
            return None
        except docker.errors.DockerException as exc:
            raise DockerError(str(exc)) from exc

    def status(self, container: str) -> str | None:
        """Read-only: ``running``, ``exited``... (None if the container does not exist)."""
        docker = self._docker()
        try:
            return str(self._client.containers.get(container).status)  # type: ignore[union-attr]
        except docker.errors.NotFound:
            return None
        except docker.errors.DockerException as exc:
            raise DockerError(str(exc)) from exc

    def exit_state(self, container: str) -> tuple[bool | None, int | None] | None:
        """Read-only: ``(OOMKilled, exit code)`` of the container's last run (None if it does not exist)."""
        docker = self._docker()
        try:
            state = self._client.containers.get(container).attrs.get("State", {})  # type: ignore[union-attr]
        except docker.errors.NotFound:
            return None
        except docker.errors.DockerException as exc:
            raise DockerError(str(exc)) from exc
        code = state.get("ExitCode")
        return (bool(state["OOMKilled"]) if "OOMKilled" in state else None), (int(code) if isinstance(code, int) else None)

    def restart(self, container: str, timeout_s: int = 10) -> str:
        docker = self._docker()
        try:
            obj = self._client.containers.get(container)  # type: ignore[union-attr]
            obj.restart(timeout=timeout_s)
            obj.reload()
            return str(obj.status)
        except docker.errors.DockerException as exc:
            raise DockerError(str(exc)) from exc
