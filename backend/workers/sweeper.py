"""Orphan sweeper — crash recovery for the worker pool (plan WP-3).

The worker container runs this beside the RQ worker (see the worker command
in docker-compose.yml). Every SWEEP_INTERVAL_S it re-enqueues process_job
for jobs stuck in an active status whose updated_at is older than
STALE_AFTER_S: the cancel watcher heartbeats updated_at every ~5s, so a job
whose worker died mid-stage goes stale and gets reclaimed, while a job a
live worker is working on never does. Re-enqueue duplicates are harmless —
process_job is idempotent (terminal statuses no-op; a re-runnable stage
skips work whose output already exists).
"""
from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from backend.app import db as db_mod
from backend.app import queue as queue_mod
from backend.app.models import Job, JobStatus

logger = logging.getLogger(__name__)

# WP-3 kickoff constants: stale threshold 5 min, sweep interval 60s.
STALE_AFTER_S = 300
SWEEP_INTERVAL_S = 60

# Statuses that mean "queued or work in flight". Everything else is terminal
# (DONE/FAILED/CANCELLED) and the sweeper must leave it alone.
ACTIVE_STATUSES = (
    JobStatus.PENDING,
    JobStatus.DOWNLOADING,
    JobStatus.TRANSCRIBING,
    JobStatus.ANALYZING_FRAMES,
    JobStatus.GENERATING_NOTE,
    JobStatus.GENERATING_PPT,
)


def sweep_stale_jobs() -> list[str]:
    """Re-enqueue process_job for stale active jobs. Returns re-enqueued ids."""
    cutoff = datetime.now(UTC) - timedelta(seconds=STALE_AFTER_S)
    with db_mod.SessionLocal() as session:
        stale_ids = list(
            session.scalars(
                select(Job.id)
                .where(
                    Job.status.in_(ACTIVE_STATUSES),
                    Job.updated_at < cutoff,
                )
                .order_by(Job.created_at)
            ).all()
        )
    requeued: list[str] = []
    for job_id in stale_ids:
        try:
            queue_mod.enqueue("process_job", job_id)
            requeued.append(job_id)
        except Exception:
            # Redis down: log and move on; the next sweep retries.
            logger.exception("sweeper: failed to re-enqueue stale job %s", job_id)
    if requeued:
        logger.info("sweeper: re-enqueued %d stale job(s): %s", len(requeued), requeued)
    return requeued


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logger.info(
        "orphan sweeper started (interval=%ss, stale_after=%ss)",
        SWEEP_INTERVAL_S,
        STALE_AFTER_S,
    )
    while True:
        try:
            sweep_stale_jobs()
        except Exception:
            logger.exception("sweeper: sweep cycle failed; continuing")
        time.sleep(SWEEP_INTERVAL_S)


if __name__ == "__main__":
    main()
