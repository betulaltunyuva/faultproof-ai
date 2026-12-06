"""Self-recovery reliability (Feature 11): the platform's own health, a progress-based watchdog, circuit breakers and admission control.

Built on top of the crash-proof orchestration (runs, checkpoints, action ledger, reconciliation), not instead of it.
"""

from app.reliability.config import ReliabilityConfig
from app.reliability.core import Reliability
from app.reliability.runtime import DEPS, PROGRESS, beat

__all__ = ["DEPS", "PROGRESS", "Reliability", "ReliabilityConfig", "beat"]
