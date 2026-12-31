"""RQ queue access. The only place that touches Redis for job dispatch.

Connection is lazy: importing this module never connects. Tests monkeypatch
enqueue() instead of standing up Redis.
"""
from __future__ import annotations

import redis
from rq import Queue

from backend.app.config import settings

QUEUE_NAME = "videonote"

_queue: Queue | None = None


def get_queue() -> Queue:
    global _queue
    if _queue is None:
        _queue = Queue(QUEUE_NAME, connection=redis.Redis.from_url(settings.redis_url))
    return _queue


def enqueue(task: str, *args, **kwargs) -> str:
    """Enqueue backend.workers.tasks.<task>. Returns the RQ job id."""
    rq_job = get_queue().enqueue(f"backend.workers.tasks.{task}", *args, **kwargs)
    return rq_job.id


# Per-stage execution budgets (2026-12-31): the RQ default job timeout
# (180s) killed long-video transcriptions — CPU whisper runs at RTF ~0.5,
# so a 20-minute video needs ~10 minutes, far past the 180s default
# (live: JobTimeoutException on a MAGI-2 video at the transcribe stage).
# Each job status maps to the stage that STARTS at it; the timeout is that
# stage's budget. Every dispatch point (API create/retry/upload, sweeper
# stale reclaim, runner stage chaining) goes through enqueue_process_job so
# the budgets live in exactly one place. rq enforces job.timeout per job
# (worker/base.py: `job.timeout or DEFAULT_TIMEOUT`), so this needs no
# worker restart or container recreate.
STATUS_STAGE_TIMEOUTS: dict[str, int] = {
    "pending": 600,            # download
    "downloading": 7200,       # transcribe — long videos, CPU whisper
    "transcribing": 900,       # frames — ffmpeg extraction on long videos
    "analyzing_frames": 3600,  # note — slow local LLM gateway
    "generating_note": 3600,   # ppt — LLM + render
    "generating_ppt": 3600,    # ppt resume (sweeper reclaim after a crash)
}
DEFAULT_JOB_TIMEOUT_S = 600


def enqueue_process_job(job_id: str, status: str | None = None) -> str:
    """Enqueue process_job with the stage-appropriate execution budget.

    ``status`` is the job's current status value; it decides which stage the
    next task will run and therefore the timeout budget. Unknown/None falls
    back to DEFAULT_JOB_TIMEOUT_S.
    """
    timeout = STATUS_STAGE_TIMEOUTS.get(status or "", DEFAULT_JOB_TIMEOUT_S)
    return enqueue("process_job", job_id, job_timeout=timeout)
