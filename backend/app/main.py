"""FaultProof AI API entry point: ``uvicorn app.main:app --reload --port 8000``."""

from __future__ import annotations

from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.adapters.system_registry import SystemRegistry
from app.api.routes import router
from app.config.settings import get_settings


def create_app(registry: SystemRegistry | None = None, http: httpx.AsyncClient | None = None) -> FastAPI:
    settings = get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):  # type: ignore[no-untyped-def]
        app.state.registry = registry or SystemRegistry.from_directory(settings.systems_dir)
        app.state.http = http or httpx.AsyncClient(timeout=settings.http_timeout_s)
        yield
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


app = create_app()
