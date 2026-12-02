"""Read-only endpoints that serve the committed experiment results to the dashboard.

The files are written by ``scripts/experiment_report.py`` and committed, so the dashboard works on a fresh
clone of the repository (the raw experiments database is local and not part of it).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import re

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse

router = APIRouter(prefix="/experiments")

REPORTS_DIR = Path(__file__).resolve().parents[3] / "experiments" / "reports"


def _reports_dir(request: Request) -> Path:
    return getattr(request.app.state, "reports_dir", REPORTS_DIR)


@router.get("/summary")
async def experiments_summary(request: Request) -> dict[str, Any]:
    """Phase 5 results (every rate with k/n and its 95% Wilson interval)."""
    path = _reports_dir(request) / "phase5_summary.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="no experiment summary has been generated yet") from exc
    except ValueError as exc:
        raise HTTPException(status_code=500, detail="experiment summary is not valid JSON") from exc


@router.get("/ablation")
async def list_ablations(request: Request) -> list[str]:
    """Names of the generated ablation studies (``ablation_<name>.json``). Empty until one has been run."""
    return sorted(p.stem.removeprefix("ablation_") for p in _reports_dir(request).glob("ablation_*.json"))


@router.get("/ablation/{name}")
async def get_ablation(name: str, request: Request) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name) or name.startswith("."):
        raise HTTPException(status_code=422, detail="invalid name")
    path = _reports_dir(request) / f"ablation_{name}.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"no ablation study '{name}'") from exc
    except ValueError as exc:
        raise HTTPException(status_code=500, detail="ablation study is not valid JSON") from exc


@router.get("/report", response_class=PlainTextResponse)
async def experiments_report(request: Request) -> str:
    """The full Markdown report the summary belongs to."""
    path = _reports_dir(request) / "phase5_report.md"
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="no experiment report has been generated yet") from exc
