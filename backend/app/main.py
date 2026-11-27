"""FaultProof AI API entry point: ``uvicorn app.main:app --reload --port 8000``."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.adapters.system_registry import SystemRegistry
from app.agents.monitoring_agent import MonitoringAgent
from app.agents.orchestrator import Orchestrator
from app.api.routes import router
from app.config.settings import get_settings
from app.database.incidents import IncidentRepository
from app.llm import LLMProvider, create_provider
from app.tools.executor_client import ExecutorClient


def create_app(
    registry: SystemRegistry | None = None,
    http: httpx.AsyncClient | None = None,
    incidents: IncidentRepository | None = None,
    start_monitoring: bool = False,
    llm: LLMProvider | None = None,
) -> FastAPI:
    settings = get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):  # type: ignore[no-untyped-def]
        app.state.registry = registry or SystemRegistry.from_directory(settings.systems_dir)
        app.state.http = http or httpx.AsyncClient(timeout=settings.http_timeout_s)
        app.state.incidents = incidents or IncidentRepository(settings.db_path)
        tasks: list[asyncio.Task[None]] = []
        orchestrator: Orchestrator | None = None
        provider: LLMProvider | None = None
        if start_monitoring:
            provider = llm or create_provider(settings.llm_provider, settings.llm_model, settings.llm_api_key)
            executor = ExecutorClient(app.state.http, settings.executor_url) if settings.executor_url else None
            orchestrator = Orchestrator(app.state.registry, app.state.http, app.state.incidents, provider, executor)
            orchestrator.resume_pending()
            for system in app.state.registry.all():
                if system.monitoring is not None:
                    agent = MonitoringAgent(
                        system, app.state.http, app.state.incidents, on_incident_opened=orchestrator.schedule
                    )
                    tasks.append(asyncio.create_task(agent.run_forever(), name=f"monitoring-{system.system_id}"))
        yield
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if orchestrator is not None:
            await orchestrator.shutdown()
        if provider is not None and llm is None and hasattr(provider, "aclose"):
            await provider.aclose()
        if http is None:
            await app.state.http.aclose()

    app = FastAPI(
        title="FaultProof AI",
        description="Multi-agent autonomous failure diagnosis and verified recovery.",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_origins),
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(router)
    return app


app = create_app(start_monitoring=True)
