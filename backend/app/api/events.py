"""Read-only live-update stream (Server-Sent Events) for the dashboard.

The stream only *announces* that an incident or an agent decision changed; the dashboard then re-reads the
data through the normal API. It never carries commands and changes nothing. If the connection drops the
dashboard falls back to its periodic refresh.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from contextlib import closing
from collections.abc import AsyncIterator

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from app.database.incidents import IncidentRepository

router = APIRouter(tags=["events"])

POLL_S = 1.0
PING_S = 15.0
MAX_STREAM_S = 3600.0


def change_signature(repo: IncidentRepository, limit: int = 200) -> dict[str, tuple[str, str, int]]:
    """Read-only fingerprint of the newest incidents: ``{incident_id: (status, updated_at, last decision id)}``.

    Two equal signatures mean nothing an agent wrote changed in between.
    """
    try:
        with closing(sqlite3.connect(repo.db_path, timeout=5.0)) as conn:
            rows = conn.execute(
                """
                SELECT i.incident_id, i.status, i.updated_at,
                       COALESCE((SELECT MAX(d.id) FROM agent_decisions d WHERE d.incident_id = i.incident_id), 0)
                FROM incidents i ORDER BY i.seq DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
    except sqlite3.OperationalError:  # the tables do not exist yet: nothing has happened
        return {}
    return {r[0]: (r[1], r[2], int(r[3])) for r in rows}


def sse(event: str, data: dict[str, object]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


async def change_events(
    repo: IncidentRepository,
    is_disconnected,  # type: ignore[no-untyped-def]  # async callable returning bool
    poll_s: float = POLL_S,
    ping_s: float = PING_S,
    max_seconds: float = MAX_STREAM_S,
) -> AsyncIterator[str]:
    """Yield a ``hello`` event, then one ``change`` event per poll in which some incident or decision changed."""
    previous = await asyncio.to_thread(change_signature, repo)
    yield sse("hello", {"incidents": len(previous)})
    started = last_sent = time.monotonic()
    while time.monotonic() - started < max_seconds:
        await asyncio.sleep(poll_s)
        if await is_disconnected():
            return
        current = await asyncio.to_thread(change_signature, repo)
        changed = sorted(i for i, sig in current.items() if previous.get(i) != sig)
        previous = current
        if changed:
            yield sse("change", {"incidents": changed})
            last_sent = time.monotonic()
        elif time.monotonic() - last_sent >= ping_s:
            yield ": ping\n\n"  # keeps proxies from closing an idle stream
            last_sent = time.monotonic()


@router.get("/events/stream")
async def events_stream(request: Request, max_seconds: float = MAX_STREAM_S) -> StreamingResponse:
    """``text/event-stream``: ``hello`` once, then ``change`` (ids of changed incidents) whenever an incident or agent decision changes."""
    gen = change_events(request.app.state.incidents, request.is_disconnected, max_seconds=max(0.1, min(max_seconds, MAX_STREAM_S)))
    return StreamingResponse(
        gen,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )
