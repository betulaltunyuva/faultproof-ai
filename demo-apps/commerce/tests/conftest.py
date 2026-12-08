r"""Test setup for the commerce demo app (run separately from the backend tests).

    backend\.venv\Scripts\python.exe -m pytest demo-apps/commerce/tests

The service directories are named ``order-service`` / ``inventory-service`` (the Dockerfile copies them to ``service/``), so they are loaded by path.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
from pathlib import Path

import pytest

APP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_ROOT))
os.environ.setdefault("RELEASE_STATE_PATH", str(Path(tempfile.mkdtemp(prefix="fp-release-")) / "default.json"))


_LOADED: dict[str, object] = {}


def load_service(directory: str, name: str):  # type: ignore[no-untyped-def]
    """Loaded once per test run: the Prometheus metrics of a service module can only be registered once."""
    if name in _LOADED:
        return _LOADED[name]
    spec = importlib.util.spec_from_file_location(name, APP_ROOT / directory / "app.py")
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    _LOADED[name] = module
    return module


@pytest.fixture
def fresh(tmp_path):  # type: ignore[no-untyped-def]
    """Resets what a service module keeps between tests: its release state file, fault configuration and leak."""

    def reset(module):  # type: ignore[no-untyped-def]
        from common.observability import ChaosConfig
        from common.release import ReleaseManager

        old = module.app.state.release
        module.app.state.release = ReleaseManager(old.service, module.logger, str(tmp_path / f"{old.service}-release.json"), versions=old.versions)
        module.app.state.chaos = ChaosConfig()

    return reset
