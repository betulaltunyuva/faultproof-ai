"""Names and helpers shared by the file-processing components (the contract between API, worker and result service)."""

from __future__ import annotations

import hashlib
import os

QUEUE_KEY = "fileproc:queue"
HEARTBEAT_KEY = "fileproc:worker:heartbeat"
HEARTBEAT_TTL_S = int(os.getenv("HEARTBEAT_TTL_S", "5"))
JOB_TTL_S = 3600
MAX_CONTENT_CHARS = 4000  # small synthetic files only: nothing here ever reads a real file


def job_key(job_id: str) -> str:
    return f"fileproc:job:{job_id}"


def process_content(content: str, operation: str) -> dict[str, str]:
    """What the worker "does" with a file: a checksum or a word/line count of the synthetic text."""
    if operation == "checksum":
        return {"result": hashlib.sha256(content.encode("utf-8")).hexdigest()}
    return {"result": f"lines={len(content.splitlines())} words={len(content.split())}"}
