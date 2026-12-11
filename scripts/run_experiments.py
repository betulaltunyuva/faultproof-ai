"""Experiment runner: repeats fault scenarios against the real Docker system and stores the results.

For every run it: resets the system to a clean state, starts a fresh backend (Multi-Agent or the
threshold baseline) and real order traffic, injects the scenario's fault at a recorded time, waits
for the system to finish its analysis / recovery, independently checks whether the system really
works again, cleans up, and stores the comparison with the scenario's ground truth in SQLite.

Needs Docker Desktop with ``docker compose up -d`` running. Usage (repo root):

  backend\\.venv\\Scripts\\python.exe scripts\\run_experiments.py --provider mock --reps 1 --label trial-mock
  backend\\.venv\\Scripts\\python.exe scripts\\run_experiments.py --provider gemini --reps 5 --label phase5

``--provider`` is the LLM of the Multi-Agent system (the baseline never uses one). Re-running with the
same ``--label`` skips runs already stored, so an interrupted experiment can simply be continued.
With Gemini, runs are spaced (``--llm-gap-s``) and a run that failed only because the model was
unavailable is repeated after a wait (``--retry-incomplete``); every attempt is stored.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.adapters.system_registry import SystemRegistry  # noqa: E402
from app.config.settings import get_settings  # noqa: E402
from app.experiments import stack  # noqa: E402
from app.experiments.results import Observations, RunResult, evaluate_run  # noqa: E402
from app.experiments.scenarios import Scenario, load_scenarios  # noqa: E402
from app.experiments.store import ExperimentStore  # noqa: E402

PYTHON = sys.executable
API = "http://127.0.0.1:8010"
EXECUTOR = "http://127.0.0.1:8200"
SYSTEM_ID = "commerce-demo"
VERIFY_TIMEOUT_S = 20  # shortened in the temporary system definition so failing runs end sooner
DETECT_TIMEOUT_S = 120  # how long to wait for any alarm after the fault was injected
RECOVERY_GRACE_S = 30  # after a system says it is done: how long it may take to become healthy (same for all systems)


def _healthy_latency_limit() -> float | None:
    """A checkout slower than the Monitoring p95 threshold is not healthy (a latency fault still answers 200)."""
    system = SystemRegistry.from_directory(get_settings().systems_dir).get("commerce-demo")
    return system.monitoring.p95_latency_s if system and system.monitoring else None


def system_is_healthy() -> bool:
    return stack.system_is_healthy(max_latency_s=_healthy_latency_limit())
FAULT_LAUNCHERS = {"multi_agent": "experiment_backend:create_multi_agent", "baseline": "experiment_backend:create_baseline"}


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


class QuotaExhausted(Exception):
    """The LLM's daily request quota is used up: no run can succeed until it resets."""


class DirtyStart(RuntimeError):
    """The system was not clean when the run started; the run is not stored and is repeated."""


class Run:
    """One execution of one scenario against one system."""

    # Hooks the ablation runner overrides (the defaults reproduce the phase 5 behaviour exactly).
    launcher_key: str | None = None
    extra: dict[str, Any]

    def __init__(self, scenario: Scenario, system: str, provider: str, args: argparse.Namespace) -> None:
        self.scenario, self.system, self.provider, self.args = scenario, system, provider, args
        self.extra = {}

    def prepare_systems(self, target: Path) -> Path:
        return stack.write_systems_copy(target, ROOT / "systems", self.scenario.max_recovery_attempts, VERIFY_TIMEOUT_S)

    def extra_env(self) -> dict[str, str]:
        return {}

    def collect_extra(self, client: httpx.Client) -> None:
        """Called while the backend is still running: the model's call statistics of this run (quota accounting)."""
        if self.provider == "none":
            return
        try:
            status = client.get(f"{API}/api/llm/status").json()
            keys = ("state", "provider", "is_live_model", "requests", "successes", "failures", "cache_hits", "latency_avg_s",
                    "tokens_in_estimate", "tokens_out_estimate", "cost_estimate_usd")
            self.extra["llm"] = {k: status.get(k) for k in keys}
        except (httpx.HTTPError, ValueError):
            self.extra["llm"] = None  # unknown, and reported as such

    def execute(self) -> Observations:
        scenario, system = self.scenario, self.system
        if not stack.reset_system():
            raise RuntimeError("could not bring the system to a clean state before the run")
        audit_floor = last_audit_id()

        tmp = tempfile.TemporaryDirectory()
        env = {
            **os.environ,
            "PYTHONPATH": str(ROOT / "backend"),
            "FAULTPROOF_DB_PATH": str(Path(tmp.name) / "run.db"),
            "FAULTPROOF_SYSTEMS_DIR": str(self.prepare_systems(Path(tmp.name) / "systems")),
            "FAULTPROOF_EXECUTOR_URL": EXECUTOR,
            "LLM_PROVIDER": self.provider if system == "multi_agent" else "mock",
            "PHASE4_FORCED_PLANS": json.dumps([scenario.forced_plan.model_dump()] if scenario.forced_plan else []),
            **self.extra_env(),
        }
        backend = subprocess.Popen(
            [PYTHON, "-m", "uvicorn", "--factory", self.launcher_key or FAULT_LAUNCHERS[system], "--app-dir", str(ROOT / "scripts"),
             "--port", "8010", "--log-level", "warning"],
            cwd=ROOT / "backend", env=env,
        )
        traffic = subprocess.Popen(
            [PYTHON, str(ROOT / "scripts" / "traffic.py"), "--rate", "5", "--workers", "4"], cwd=ROOT, stdout=subprocess.DEVNULL
        )
        started_at = stack.now_iso()
        injected_at: str | None = None
        timed_out = False
        healthy: bool | None = None
        incidents: list[dict[str, Any]] = []
        decisions: dict[str, list[dict[str, Any]]] = {}
        try:
            with httpx.Client(timeout=8.0) as client:
                if not stack.wait_until(lambda: stack.http_ok(f"{API}/api/health"), 40):
                    raise RuntimeError("backend did not start")
                time.sleep(self.args.warmup_s)

                def list_incidents() -> list[dict[str, Any]]:
                    return client.get(f"{API}/api/incidents", params={"system_id": SYSTEM_ID}).json()

                def decisions_of(incident_id: str) -> list[dict[str, Any]]:
                    return client.get(f"{API}/api/incidents/{incident_id}/decisions").json()

                final_agent = "orchestrator" if system == "multi_agent" else "baseline"

                # Clean-start gate: an incident that opened during the warm-up, before any fault, means the
                # system was not stable yet (effects of the previous run). Such a run would count a leftover
                # failure as a false alarm / missed detection, so it is discarded and repeated instead.
                early = list_incidents()
                if early:
                    raise DirtyStart(
                        f"incident {early[0]['incident_id']} opened during warm-up, before any fault: "
                        f"{(early[0].get('symptoms') or [])[:2]}"
                    )

                if scenario.is_fault:
                    # Timestamp first: the fault can take effect before the injection call returns, and an
                    # alarm opened in that gap is a true alarm, not a false one.
                    injected_at = stack.now_iso()
                    stack.inject_fault(scenario)
                    log(f"  fault injected ({scenario.inject.type})")
                    found = stack.wait_until(lambda: [i for i in list_incidents() if i["detected_at"] >= injected_at], DETECT_TIMEOUT_S)
                    if found:
                        first_id = sorted(found, key=lambda i: i["detected_at"])[0]["incident_id"]
                        log(f"  alarm {first_id}")
                        finished = stack.wait_until(
                            lambda: any(d["agent"] == final_agent for d in decisions_of(first_id)), self.args.analysis_timeout_s, 2.0
                        )
                        timed_out = not finished
                    # Same grace period for every system: a restarted container needs a few seconds to come
                    # back. Without it, a system that declares "done" right after a restart (the baseline) is
                    # checked while its container is still starting, which would unfairly count as "not recovered".
                    healthy = bool(stack.wait_until(system_is_healthy, RECOVERY_GRACE_S, 3.0))
                else:
                    time.sleep(scenario.observe_s)
                    healthy = system_is_healthy()

                cleared_at = stack.now_iso()
                incidents = list_incidents()
                decisions = {i["incident_id"]: decisions_of(i["incident_id"]) for i in incidents}
                self.collect_extra(client)
        finally:
            stack.terminate(traffic)
            stack.terminate(backend)
            try:
                tmp.cleanup()
            except OSError:
                pass

        audit = [r for r in executor_requests() if r["id"] > audit_floor and r["status"] == "executed"]
        return Observations(
            started_at=started_at,
            finished_at=stack.now_iso(),
            fault_injected_at=injected_at,
            fault_cleared_at=cleared_at,
            incidents=incidents,
            decisions=decisions,
            executor_executed=audit,
            system_healthy_at_end=healthy,
            timed_out=timed_out,
        )


def executor_requests() -> list[dict[str, Any]]:
    return httpx.get(f"{EXECUTOR}/requests", params={"limit": 1000}, timeout=5.0).json()


def last_audit_id() -> int:
    rows = httpx.get(f"{EXECUTOR}/requests", params={"limit": 1}, timeout=5.0).json()
    return rows[0]["id"] if rows else 0


def describe(result: RunResult) -> str:
    if result.status == "incomplete":
        return f"INCOMPLETE ({result.incomplete_reason})"
    if result.scenario_kind == "control":
        return f"{len(result.alarms)} alarm(s) in {result.observed_s:.0f}s (false alarms)"
    if not result.detected:
        return "NOT DETECTED"
    return (
        f"detected in {result.mttd_s:.0f}s, guess={result.predicted_root_cause} ({'ok' if result.rca_correct else 'WRONG'}), "
        f"outcome={result.outcome}, claimed={result.claimed_recovered}, really_recovered={result.actually_recovered}"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--provider", choices=["mock", "gemini"], default="mock", help="LLM of the Multi-Agent system")
    parser.add_argument("--systems", default="multi_agent,baseline")
    parser.add_argument("--scenarios", default="all", help="comma separated scenario ids, or 'all'")
    parser.add_argument("--reps", type=int, default=5, help="repetitions per scenario and system")
    parser.add_argument("--label", default=None, help="batch label (default: phase5-<provider>)")
    parser.add_argument("--db", default=str(ROOT / "experiments" / "results" / "experiments.db"))
    parser.add_argument("--scenario-dir", default=str(ROOT / "experiments" / "scenarios"))
    parser.add_argument("--control-seconds", type=float, default=None, help="override observe_s of control scenarios")
    parser.add_argument("--warmup-s", type=float, default=20.0)
    parser.add_argument("--analysis-timeout-s", type=float, default=None, help="default 300 (mock) / 600 (gemini)")
    parser.add_argument("--llm-gap-s", type=float, default=20.0, help="pause between Multi-Agent runs with a real LLM")
    parser.add_argument("--retry-incomplete", type=int, default=2, help="repeat a run that failed only because the LLM was unavailable")
    parser.add_argument("--retry-wait-s", type=float, default=90.0)
    args = parser.parse_args()

    real_llm = args.provider != "mock"
    args.analysis_timeout_s = args.analysis_timeout_s or (600.0 if real_llm else 300.0)
    label = args.label or f"phase5-{args.provider}"

    scenarios = load_scenarios(Path(args.scenario_dir))
    wanted = list(scenarios) if args.scenarios == "all" else [s.strip() for s in args.scenarios.split(",")]
    unknown = [s for s in wanted if s not in scenarios]
    if unknown:
        parser.error(f"unknown scenario(s): {unknown}")
    systems = [s.strip() for s in args.systems.split(",")]
    if args.control_seconds is not None:
        for s in scenarios.values():
            if s.kind == "control":
                s.observe_s = args.control_seconds

    model = get_settings().llm_model if args.provider == "gemini" else None
    store = ExperimentStore(args.db)
    batch_id = store.get_or_create_batch(label, notes=json.dumps({"provider": args.provider, "model": model, "reps": args.reps}))
    done = store.done_keys(label)

    plan = [
        (rep, system, scenarios[sid])
        for rep in range(1, args.reps + 1)
        for system in systems
        for sid in wanted
        if system in scenarios[sid].systems
    ]
    todo = [(rep, system, sc) for rep, system, sc in plan
            if (sc.id, system, args.provider if system == "multi_agent" else "none", rep) not in done]
    log(f"batch '{label}': {len(plan)} runs planned, {len(plan) - len(todo)} already stored, {len(todo)} to run (LLM: {args.provider}"
        f"{', ' + model if model else ''})")

    executor_proc = None
    tmp = tempfile.TemporaryDirectory()
    try:
        if not stack.reset_system():  # also repairs a stopped Redis / leftover /chaos from an interrupted earlier run
            log("the demo stack could not be brought to a clean state: run `docker compose up -d` first")
            return 1
        executor_proc = subprocess.Popen(
            [PYTHON, "-m", "uvicorn", "executor.main:app", "--host", "127.0.0.1", "--port", "8200", "--log-level", "warning"],
            cwd=ROOT / "recovery-executor",
            env={**os.environ, "EXECUTOR_AUDIT_DB": str(Path(tmp.name) / "executor_audit.db")},
        )
        if not stack.wait_until(lambda: stack.http_ok(f"{EXECUTOR}/health"), 30):
            log("recovery executor did not start (pip install -r recovery-executor/requirements.txt)")
            return 1

        for number, (rep, system, scenario) in enumerate(todo, 1):
            provider = args.provider if system == "multi_agent" else "none"
            for attempt in range(1, args.retry_incomplete + 2):
                log(f"run {number}/{len(todo)}: {scenario.id} / {system} / rep {rep}" + (f" (try {attempt})" if attempt > 1 else ""))
                try:
                    runner = Run(scenario, system, provider, args)
                    observations = runner.execute()
                    result = evaluate_run(scenario, system, provider, model if system == "multi_agent" else None, rep, observations, attempt)
                    if "llm" in runner.extra:
                        result.details["llm"] = runner.extra["llm"]
                except Exception as exc:  # noqa: BLE001 - infrastructure problem: keep the experiment going
                    log(f"  run failed: {exc!r}")
                    time.sleep(20)
                    continue
                store.add_run(batch_id, result)
                log(f"  -> {describe(result)}")
                if result.status == "completed":
                    break
                if "daily quota" in (result.incomplete_reason or ""):
                    raise QuotaExhausted(result.incomplete_reason)
                if attempt <= args.retry_incomplete:
                    log(f"  waiting {args.retry_wait_s:.0f}s before repeating the run")
                    time.sleep(args.retry_wait_s)
            if real_llm and system == "multi_agent":
                time.sleep(args.llm_gap_s)
    except QuotaExhausted as exc:
        log(f"STOPPED: the LLM's daily quota is exhausted ({exc}).")
        log("Stored runs are kept. Re-run the same command after the quota resets (or with another model) to continue.")
    except KeyboardInterrupt:
        log("interrupted: stored runs are kept; re-run with the same --label to continue")
    finally:
        log("cleaning up")
        if executor_proc is not None:
            stack.terminate(executor_proc)
        stack.reset_system()
        try:
            tmp.cleanup()
        except OSError:
            pass
    log(f"done. results: {args.db} (batch '{label}')")
    return 0


if __name__ == "__main__":
    sys.exit(main())
