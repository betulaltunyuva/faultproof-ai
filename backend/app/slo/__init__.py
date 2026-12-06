"""SLO-aware self-healing: measure whether a service gives users good-enough service (not only whether it answers)."""

from app.slo.evaluator import ServiceSlo, SloReport, WindowStats, collect_window, evaluate_slo
from app.slo.store import SloStore

__all__ = ["ServiceSlo", "SloReport", "SloStore", "WindowStats", "collect_window", "evaluate_slo"]
