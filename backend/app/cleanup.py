"""Artifact TTL cleanup (WP-9 hardening).

Deletes jobs older than settings.artifact_ttl_days: the DB row (artifacts
cascade through the ORM relationship) AND the data/jobs/<id> directory.
Run by the worker's sweeper on an hourly maintenance gate
(backend/workers/sweeper.run_maintenance); also callable directly
(dry_run=True logs/returns what would go).

The same gate also sweeps ORPHAN job dirs (sweep_orphan_job_dirs): a
data/jobs/<id> dir with no matching jobs row would leak forever under the
row-based TTL, so the sweep deletes the well-formed, aged-out ones.

Cleanup semantics follow VideoNote-MCP: ONLY per-job artifacts expire.
data/models (shared whisper cache) and data/config are never touched —
this module only ever removes paths under data/jobs/<job_id>.

Note on active jobs: the TTL is age-based, not status-based. A job stuck
in an active status for longer than the TTL is deleted too — such a job
is pathological (the sweeper reclaims stale actives within minutes), and
keeping it forever would defeat the TTL's purpose. The worker's runner
tolerates the row disappearing mid-flight (unknown ids are no-ops).
"""
from __future__ import annotations

import logging
import re
import shutil
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from backend.app import db as db_mod
from backend.app.config import settings
from backend.app.models import Job

logger = logging.getLogger(__name__)


def cleanup_expired_jobs(
    *,
    dry_run: bool = False,
    ttl_days: int | None = None,
    now: datetime | None = None,
) -> dict:
    """Delete (or list, when dry_run) jobs older than the TTL.

    Returns a summary dict: {"disabled", "ttl_days", "deleted"/"would_delete",
    "failed"}. ttl_days=None reads settings.artifact_ttl_days; <=0 disables.
    Per-job failures are logged and collected, never fatal: one bad row
    must not stall the rest of the cleanup.
    """
    ttl = settings.artifact_ttl_days if ttl_days is None else ttl_days
    if ttl <= 0:
        return {"disabled": True, "ttl_days": ttl, "deleted": [], "failed": []}

    now = now or datetime.now(UTC)
    cutoff = now - timedelta(days=ttl)
    with db_mod.SessionLocal() as session:
        expired = list(session.scalars(select(Job).where(Job.created_at < cutoff)))
        summary: dict = {
            "disabled": False,
            "ttl_days": ttl,
            "cutoff": cutoff.isoformat(),
            "deleted": [],
            "failed": [],
        }
        if dry_run:
            summary["would_delete"] = [job.id for job in expired]
            return summary

        for job in expired:
            job_id = job.id
            try:
                # ORM delete cascades to artifacts (delete-orphan on the
                # Job.artifacts relationship).
                session.delete(job)
                session.commit()
                # Only ever inside data/jobs/ — models/config are untouched.
                shutil.rmtree(settings.data_dir / "jobs" / job_id, ignore_errors=True)
                summary["deleted"].append(job_id)
                logger.info("cleanup: deleted expired job %s (ttl=%dd)", job_id, ttl)
            except Exception:
                session.rollback()
                logger.exception("cleanup: failed to delete job %s", job_id)
                summary["failed"].append(job_id)
    return summary


# Orphan job-dir sweep: the TTL pass deletes by DB row, so a directory whose
# row never committed (crash between row commit and dir creation, an
# out-of-band row delete, ...) would leak forever. Two guards keep it safe:
#   1. only entries named like job ids (32-char lowercase hex) are considered;
#   2. only dirs whose mtime is older than ORPHAN_MIN_AGE_S — a dir created
#      moments ago whose row commit is momentarily invisible is never touched.
ORPHAN_MIN_AGE_S = 3600
_JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def sweep_orphan_job_dirs(
    *,
    dry_run: bool = False,
    min_age_s: int = ORPHAN_MIN_AGE_S,
    now: datetime | None = None,
) -> dict:
    """Delete data/jobs/<id> dirs that have no matching jobs row.

    Returns {"scanned", "deleted"/"would_delete", "failed"}. Per-dir failures
    are logged and collected, never fatal. data/models and data/config are
    never touched (same contract as cleanup_expired_jobs).
    """
    base = settings.data_dir / "jobs"
    summary: dict = {"scanned": 0, "deleted": [], "failed": []}
    if dry_run:
        summary["would_delete"] = []
    if not base.is_dir():
        return summary
    now = now or datetime.now(UTC)
    with db_mod.SessionLocal() as session:
        known = {job_id for (job_id,) in session.execute(select(Job.id))}
    for entry in sorted(base.iterdir()):
        if not entry.is_dir() or not _JOB_ID_RE.match(entry.name):
            continue
        summary["scanned"] += 1
        if entry.name in known:
            continue
        try:
            age_s = now.timestamp() - entry.stat().st_mtime
        except OSError:
            continue  # vanished mid-sweep
        if age_s < min_age_s:
            continue
        if dry_run:
            summary["would_delete"].append(entry.name)
            continue
        try:
            shutil.rmtree(entry)
            summary["deleted"].append(entry.name)
            logger.info(
                "cleanup: swept orphan job dir %s (no DB row, age=%.0fs)",
                entry.name,
                age_s,
            )
        except Exception:
            logger.exception("cleanup: failed to sweep orphan dir %s", entry.name)
            summary["failed"].append(entry.name)
    return summary
