"""RQ task entry points.

Worker command (docker-compose.yml): rq worker videonote, with the orphan
sweeper (backend/workers/sweeper.py) running beside it in the same container.
Tasks are enqueued by dotted path from backend.app.queue.enqueue().

process_job lives in backend/workers/runner.py (the stage runner); this
module is its stable RQ address.
"""
from __future__ import annotations

import logging

from backend.workers.runner import process_job  # noqa: F401

# RQ configures its OWN loggers only; application loggers (backend.workers.*)
# would drop everything below WARNING. This module is imported in the worker
# process, so configure the root logger here. basicConfig is a no-op when a
# handler already exists, so it never fights rq's setup.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
