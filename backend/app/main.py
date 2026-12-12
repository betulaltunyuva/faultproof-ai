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
from app.api.anomaly import learned_detection_not_ready
from app.api.chaos import LabAccess
from app.api.routes import router
from app.chaos.catalog import load_catalog
from app.chaos.driver import DockerFaultDriver, FaultDriver
from app.chaos.lab import ChaosLab
from app.chaos.store import ChaosStore
from app.config.settings import REPO_ROOT, get_settings
from app.database.approvals import ApprovalStore
from app.durability import DurabilityStore
from app.database.simulations import SimulationStore
from app.database.outcomes import OutcomeStore
from app.reliability import Reliability, ReliabilityConfig
from app.reliability.core import Watchdog
from app.database.strategies import StrategyStore
from app.security.events import SecurityMonitor, SecurityStore
from app.security.grant import GrantSigner
from app.simulation.runtime import DockerComposeRuntime
from app.simulation.simulator import Simulator
from app.database.incidents import IncidentRepository
from app.memory.store import MemoryStore
from app.predictive import PredictiveStore
from app.llm import LLMProvider, MeteredProvider, create_provider
from app.tools.executor_client import ExecutorClient


def create_app(
    registry: SystemRegistry | None = None,
    http: httpx.AsyncClient | None = None,
    incidents: IncidentRepository | None = None,
    start_monitoring: bool = False,
    llm: LLMProvider | None = None,
    fault_driver: FaultDriver | None = None,
    lab_access: LabAccess | None = None,
    approver_token: str | None = None,
) -> FastAPI:
    settings = get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):  # type: ignore[no-untyped-def]
        app.state.registry = registry or SystemRegistry.from_directory(settings.systems_dir)
        app.state.http = http or httpx.AsyncClient(timeout=settings.http_timeout_s)
        app.state.incidents = incidents or IncidentRepository(settings.db_path)
        app.state.approvals = ApprovalStore(app.state.incidents.db_path)
        app.state.memory = MemoryStore(settings.memory_db_path or app.state.incidents.db_path)
        app.state.strategies = StrategyStore(app.state.incidents.db_path)
        app.state.outcomes = OutcomeStore(app.state.incidents.db_path)
        app.state.security_store = SecurityStore(app.state.incidents.db_path)
        app.state.security_store.mark_interrupted()
        app.state.durability = DurabilityStore(app.state.incidents.db_path)
        app.state.predictive_store = PredictiveStore(app.state.incidents.db_path)
        app.state.reliability = Reliability(app.state.incidents.db_path, ReliabilityConfig.from_env())
        app.state.reliability.store.event("backend_started", "backend", "the backend process started; interrupted runs of earlier processes are resumed by the orchestrator")
        # requests of runs that another, still living backend worker owns are left alone; everything else was asked by a process that is gone
        alive = tuple(r.incident_id for r in app.state.durability.list_runs(500) if r.finished_at is None and app.state.durability.lease_live(r))
        app.state.approvals.cancel_pending("the backend restarted; nobody was waiting for this request any more", keep_incidents=alive) if alive else app.state.approvals.cancel_pending("the backend restarted; nobody was waiting for this request any more")
        app.state.allowed_origins = tuple(settings.cors_origins)
        app.state.approver_token = approver_token if approver_token is not None else settings.approver_token
        app.state.lab_access = lab_access or LabAccess(settings.chaos_lab_enabled, settings.chaos_lab_token)
        lab: ChaosLab | None = None
        if fault_driver is not None or settings.chaos_lab_enabled:
            urls = {str(sy.system_id): str(sy.verification.endpoint) for sy in app.state.registry.all()}
            driver = fault_driver or DockerFaultDriver(urls, settings.toxiproxy_url, max_latency_s=0.5)
            app.state.chaos_store = ChaosStore(app.state.incidents.db_path)
            lab = ChaosLab(
                app.state.registry,
                app.state.incidents,
                app.state.chaos_store,
                driver,
                load_catalog(settings.scenarios_dir, settings.lab_scenarios_dir),
                toxiproxy_available=settings.toxiproxy_url is not None,
                learned_detection=lambda system_id, services: learned_detection_not_ready(app, system_id, services),
            )
            app.state.chaos = lab
            await lab.recover_stale()
        tasks: list[asyncio.Task[None]] = []
        app.state.monitors = {}  # system id -> MonitoringAgent (read by the anomaly endpoint)
        orchestrator: Orchestrator | None = None
        provider: LLMProvider | None = None
        if start_monitoring:
            raw_provider = llm or create_provider(settings.llm_provider, settings.llm_model, settings.llm_api_key, settings.llm_max_rpm)
            provider = MeteredProvider(
                raw_provider,
                price_in_per_1m=settings.llm_price_in_per_1m,
                price_out_per_1m=settings.llm_price_out_per_1m,
                max_concurrent=app.state.reliability.config.max_concurrent_llm,
            )
            app.state.llm = provider
            executor = ExecutorClient(app.state.http, settings.executor_url) if settings.executor_url else None
            simulator = None
            if executor is not None and any(sy.simulation and sy.simulation.enabled for sy in app.state.registry.all()):
                simulator = Simulator(
                    DockerComposeRuntime(), app.state.http, executor,
                    max_parallel=max(sy.simulation.max_parallel for sy in app.state.registry.all() if sy.simulation and sy.simulation.enabled),
                )
                app.state.simulator = simulator
                app.state.simulations = SimulationStore(app.state.incidents.db_path)
                app.state.simulations.mark_interrupted()
                await simulator.cleanup_leftovers()  # sandboxes an earlier, killed backend may have left behind (fpsim-* only)
            app.state.executor = executor
            orchestrator = Orchestrator(
                app.state.registry, app.state.http, app.state.incidents, provider, executor, approvals=app.state.approvals,
                memory=app.state.memory if settings.memory_enabled else None, simulator=simulator, simulations=getattr(app.state, "simulations", None),
                security=SecurityMonitor(app.state.security_store), strategies=app.state.strategies, outcomes=app.state.outcomes, durability=app.state.durability,
                reliability=app.state.reliability,
                anomaly=lambda system_id: getattr(app.state.monitors.get(system_id), "anomaly", None),  # the learned detector of the system's Monitoring Agent
                grant_signer=GrantSigner.from_environment(REPO_ROOT) if executor is not None else None,  # the executor acts only on grants signed here
            )
            app.state.orchestrator = orchestrator
            watchdog = Watchdog(app.state.reliability, app.state.durability, orchestrator._worker_id, orchestrator.cancel_analysis, app.state.approvals)
            app.state.watchdog = watchdog
            tasks.append(asyncio.create_task(watchdog.run_forever(), name="watchdog"))
            orchestrator.resume_pending()
            tasks.append(asyncio.create_task(orchestrator.run_resume_watcher(), name="resume-watcher"))  # also takes over runs of workers that died
            for system in app.state.registry.all():
                if system.monitoring is not None:
                    agent = MonitoringAgent(
                        system, app.state.http, app.state.incidents, on_incident_opened=orchestrator.schedule, on_incident_updated=orchestrator.reanalyze_if_new,
                        predictive_store=app.state.predictive_store,
                    )
                    app.state.monitors[system.system_id] = agent
                    tasks.append(asyncio.create_task(agent.run_forever(), name=f"monitoring-{system.system_id}"))
        yield
        if lab is not None:
            await lab.shutdown()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if orchestrator is not None:
            await orchestrator.shutdown()
        if getattr(app.state, "simulator", None) is not None:
            await app.state.simulator.aclose()
        if provider is not None and llm is None and hasattr(provider, "aclose"):  # the wrapper delegates to the real client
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
