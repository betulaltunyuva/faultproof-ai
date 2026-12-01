"""Names and helpers shared by the notification API and the worker (the contract between them)."""

from __future__ import annotations

import os

QUEUE_KEY = "notifications:queue"
HEARTBEAT_KEY = "worker:heartbeat"
HEARTBEAT_TTL_S = int(os.getenv("HEARTBEAT_TTL_S", "5"))
RECORD_TTL_S = 3600


def record_key(notification_id: str) -> str:
    return f"notification:{notification_id}"
