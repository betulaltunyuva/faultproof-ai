"""Backend launchers for the experiment runner (run from backend/ with PYTHONPATH=. and ``--app-dir scripts``).

    uvicorn --factory experiment_backend:create_multi_agent ...   the real system (Planning may be forced)
    uvicorn --factory experiment_backend:create_baseline ...      the threshold-only baseline
"""

from __future__ import annotations

from app.adapters.system_registry import SystemRegistry
from app.config.settings import get_settings
from app.experiments.baseline import create_baseline_app
from phase4_backend import create as _create_multi_agent


def create_multi_agent():  # type: ignore[no-untyped-def]
    return _create_multi_agent()


def create_graph_baseline():  # type: ignore[no-untyped-def]
    from app.experiments.ablation import create_graph_baseline_app

    settings = get_settings()
    if not settings.executor_url:
        raise SystemExit("FAULTPROOF_EXECUTOR_URL is required for the baseline")
    registry = SystemRegistry.from_directory(settings.systems_dir)
    return create_graph_baseline_app(registry, str(settings.db_path), settings.executor_url)


def create_baseline():  # type: ignore[no-untyped-def]
    settings = get_settings()
    if not settings.executor_url:
        raise SystemExit("FAULTPROOF_EXECUTOR_URL is required for the baseline")
    registry = SystemRegistry.from_directory(settings.systems_dir)
    return create_baseline_app(registry, str(settings.db_path), settings.executor_url)
