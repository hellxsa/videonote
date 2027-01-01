"""Orphan sweeper — crash recovery for the worker pool (plan WP-3).

The worker container runs this beside the RQ worker (see the worker command
in docker-compose.yml). Every SWEEP_INTERVAL_S it re-enqueues process_job
for jobs stuck in an active status whose updated_at is older than
STALE_AFTER_S: the cancel watcher heartbeats updated_at every ~5s, so a job
whose worker died mid-stage goes stale and gets reclaimed, while a job a
live worker is working on never does. Re-enqueue duplicates are harmless —
process_job is idempotent (terminal statuses no-op; a re-runnable stage
skips work whose output already exists).

In-flight guard (integration fix 2026-12-30): a backlog longer than one sweep
interval would otherwise accumulate a duplicate enqueue per cycle. On a single
worker duplicates drain as fast no-ops, but on a multi-worker pool two workers
could claim the same job and run the same stage concurrently. Before enqueuing,
the sweeper now skips jobs that already have a pending or started RQ entry.
"""
from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta

from rq.job import Job as RQJob
from rq.registry import FailedJobRegistry, StartedJobRegistry
from sqlalchemy import select

from backend.app import cleanup as cleanup_mod
from backend.app import db as db_mod
from backend.app import queue as queue_mod
from backend.app.models import Job, JobStatus

logger = logging.getLogger(__name__)

# WP-3 kickoff constants: stale threshold 5 min, sweep interval 60s.
STALE_AFTER_S = 300
SWEEP_INTERVAL_S = 60

# WP-9 maintenance gate: artifact TTL cleanup, the orphan job-dir sweep,
# and RQ registry pruning run every SWEEP_INTERVAL_S * 60 seconds (~hourly),
# not every sweep tick — the stale-job query is cheap, directory deletion
# and registry fetches are not. TTL_DAYS=0 disables the TTL cleanup inside
# backend.app.cleanup regardless of the gate (the orphan sweep is not gated
# by the TTL: orphan dirs leak even when the TTL is off).
MAINTENANCE_GATE_S = SWEEP_INTERVAL_S * 60

# The only RQ task the sweeper enqueues; used to filter registry entries.
PROCESS_JOB_FUNC = "backend.workers.tasks.process_job"

# WP-9 (WP-3 follow-up): RQ accumulates registry entries over long uptimes
# (a started job whose worker died stays in StartedJobRegistry until
# something reaps it; failed jobs pile up in FailedJobRegistry). Prune
# entries whose last activity is older than 24h on the hourly maintenance
# gate. Best-effort: registry failures are logged, never fatal.
RQ_REGISTRY_MAX_AGE_S = 24 * 3600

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
        stale_rows = list(
            session.execute(
                select(Job.id, Job.status)
                .where(
                    Job.status.in_(ACTIVE_STATUSES),
                    Job.updated_at < cutoff,
                )
                .order_by(Job.created_at)
            ).all()
        )
    requeued: list[str] = []
    skipped = 0
    try:
        in_flight = _in_flight_job_ids()
    except Exception:
        # Registry inspection failed (e.g. Redis blip): fall back to the
        # pre-fix behavior. A duplicate enqueue is harmless on one worker;
        # stalled crash recovery is worse.
        logger.warning(
            "sweeper: in-flight check failed; enqueueing all stale jobs", exc_info=True
        )
        in_flight = set()
    for job_id, status in stale_rows:
        if job_id in in_flight:
            skipped += 1
            continue
        try:
            # Stage-appropriate execution budget (see queue.STATUS_STAGE_TIMEOUTS).
            queue_mod.enqueue_process_job(job_id, status.value)
            requeued.append(job_id)
        except Exception:
            # Redis down: log and move on; the next sweep retries.
            logger.exception("sweeper: failed to re-enqueue stale job %s", job_id)
    if skipped:
        logger.info("sweeper: skipped %d job(s) already queued or running", skipped)
    if requeued:
        logger.info("sweeper: re-enqueued %d stale job(s): %s", len(requeued), requeued)
    return requeued


def _in_flight_job_ids() -> set[str]:
    """Job ids that already have a pending or started RQ process_job entry.

    Failed/abandoned registry entries are deliberately NOT counted: a job
    whose worker died is exactly what the sweeper must reclaim.
    """
    rq_queue = queue_mod.get_queue()
    connection = rq_queue.connection
    registry = StartedJobRegistry(queue_mod.QUEUE_NAME, connection=connection)
    candidates = set(rq_queue.get_job_ids()) | set(registry.get_job_ids())
    in_flight: set[str] = set()
    for rq_job_id in candidates:
        try:
            rq_job = RQJob.fetch(rq_job_id, connection=connection)
        except Exception:
            continue  # expired or lost entry: not in flight
        if rq_job.func_name != PROCESS_JOB_FUNC or not rq_job.args:
            continue
        first_arg = rq_job.args[0]
        if isinstance(first_arg, str):
            in_flight.add(first_arg)
    return in_flight


def run_maintenance(*, dry_run: bool = False) -> dict:
    """Hourly-gate housekeeping (WP-9). Best-effort, never fatal.

    Each task is isolated: a failure in one is logged and recorded in the
    result dict, never propagated — housekeeping must not stall the
    sweeper's crash-recovery loop.
    """
    results: dict = {}
    try:
        results["ttl"] = cleanup_mod.cleanup_expired_jobs(dry_run=dry_run)
    except Exception:
        logger.exception("sweeper: ttl cleanup failed")
        results["ttl"] = {"error": True}
    try:
        results["orphans"] = cleanup_mod.sweep_orphan_job_dirs(dry_run=dry_run)
    except Exception:
        logger.exception("sweeper: orphan dir sweep failed")
        results["orphans"] = {"error": True}
    try:
        results["rq_registries"] = prune_rq_registries()
    except Exception:
        logger.exception("sweeper: RQ registry pruning failed")
        results["rq_registries"] = {"error": True}
    return results


def _registry_entries_older_than(connection, registry, cutoff: datetime) -> list[str]:
    """RQ job ids in ``registry`` whose last activity predates ``cutoff``.

    Age = ended_at when set (a finished/aborted job), else enqueued_at.
    Entries that no longer fetch are already reaped by RQ: skip them.
    """
    stale: list[str] = []
    for rq_job_id in registry.get_job_ids():
        try:
            rq_job = RQJob.fetch(rq_job_id, connection=connection)
        except Exception:
            continue  # expired or lost entry: nothing to prune
        ts = rq_job.ended_at or rq_job.enqueued_at
        if ts is not None and ts < cutoff:
            stale.append(rq_job_id)
    return stale


def prune_rq_registries(*, max_age_s: int = RQ_REGISTRY_MAX_AGE_S) -> dict[str, int]:
    """Prune Started/Failed registry entries older than max_age_s.

    Returns {registry_name: pruned_count}. A registry that fails (Redis
    blip, missing queue) is logged and reported as 0 — pruning is a
    hygiene task and must never take the sweeper down with it.
    """
    connection = queue_mod.get_queue().connection
    cutoff = datetime.now(UTC) - timedelta(seconds=max_age_s)
    pruned: dict[str, int] = {}
    for name, registry_cls in (
        ("started", StartedJobRegistry),
        ("failed", FailedJobRegistry),
    ):
        try:
            registry = registry_cls(queue_mod.QUEUE_NAME, connection=connection)
            stale = _registry_entries_older_than(connection, registry, cutoff)
            for rq_job_id in stale:
                registry.remove(rq_job_id)
            pruned[name] = len(stale)
            if stale:
                logger.info(
                    "sweeper: pruned %d stale %s registry entr(ies)", len(stale), name
                )
        except Exception:
            logger.warning("sweeper: failed to prune %s registry", name, exc_info=True)
            pruned[name] = 0
    return pruned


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
    # Run maintenance on the first tick too: a worker restart right after
    # deploy should not postpone an overdue cleanup by a full hour.
    next_maintenance = 0.0
    while True:
        try:
            sweep_stale_jobs()
        except Exception:
            logger.exception("sweeper: sweep cycle failed; continuing")
        if time.monotonic() >= next_maintenance:
            run_maintenance()
            next_maintenance = time.monotonic() + MAINTENANCE_GATE_S
        time.sleep(SWEEP_INTERVAL_S)


if __name__ == "__main__":
    main()
