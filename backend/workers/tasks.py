"""RQ task entry points.

Worker command (docker-compose.yml): rq worker videonote, with the orphan
sweeper (backend/workers/sweeper.py) running beside it in the same container.
Tasks are enqueued by dotted path from backend.app.queue.enqueue().

process_job lives in backend/workers/runner.py (the stage runner); this
module is its stable RQ address.
"""
from __future__ import annotations

from backend.workers.runner import process_job  # noqa: F401
