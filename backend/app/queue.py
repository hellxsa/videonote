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
