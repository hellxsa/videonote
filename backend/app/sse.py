"""SSE job progress endpoint.

MVP mechanism per docs/CONTRACTS.md: poll the jobs row once per second and
push ``event: status`` whenever (status, status_message, updated_at) changes.
No Redis pub/sub. The stream closes on terminal states (done/failed/cancelled).

Sessions are opened per poll and closed immediately: a stream can live for a
long time and must not hold a DB connection the whole duration.
"""
from __future__ import annotations

import asyncio
import json
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse

from backend.app import db as db_mod
from backend.app.auth import get_current_user
from backend.app.models import Job, JobStatus, User

router = APIRouter(tags=["sse"])

_POLL_SECONDS = 1.0
# SSE comment every ~15s of silence keeps proxies from dropping idle streams.
_KEEPALIVE_POLLS = 15
_TERMINAL_VALUES = frozenset(
    {JobStatus.DONE.value, JobStatus.FAILED.value, JobStatus.CANCELLED.value}
)


def _fetch_snapshot(job_id: str) -> dict | None:
    """One polling read in a short-lived session. None if the job is gone."""
    with db_mod.SessionLocal() as session:
        job = session.get(Job, job_id)
        if job is None:
            return None
        return {
            "status": job.status.value,
            "status_message": job.status_message,
            "updated_at": job.updated_at.isoformat() if job.updated_at else None,
        }


async def _status_stream(job_id: str):
    last: dict | None = None
    idle_polls = 0
    while True:
        snapshot = await asyncio.to_thread(_fetch_snapshot, job_id)
        if snapshot is None:  # job deleted; nothing left to watch
            return
        if last is None or snapshot != last:
            # First poll emits the current state so clients sync immediately,
            # then every change is pushed as it is observed.
            last = snapshot
            idle_polls = 0
            yield f"event: status\ndata: {json.dumps(snapshot)}\n\n"
            if snapshot["status"] in _TERMINAL_VALUES:
                return
        else:
            idle_polls += 1
            if idle_polls % _KEEPALIVE_POLLS == 0:
                yield ": keep-alive\n\n"
        await asyncio.sleep(_POLL_SECONDS)


@router.get("/api/jobs/{job_id}/events")
async def job_events(job_id: str, user: Annotated[User, Depends(get_current_user)]):
    # Ownership check in a short-lived session: the response stream below
    # manages its own DB sessions and outlives this one.
    with db_mod.SessionLocal() as session:
        job = session.get(Job, job_id)
        if job is None or job.user_id != user.id:
            # Same rule as the rest of the API: no existence leaks (404).
            raise HTTPException(
                status_code=404,
                detail={"code": "job_not_found", "message": "Job not found."},
            )
    return StreamingResponse(
        _status_stream(job_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
