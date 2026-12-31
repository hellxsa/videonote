"""Artifact TTL cleanup (WP-9 hardening).

Deletes jobs older than settings.artifact_ttl_days: the DB row (artifacts
cascade through the ORM relationship) AND the data/jobs/<id> directory.
Run by the worker's sweeper on an hourly maintenance gate
(backend/workers/sweeper.run_maintenance); also callable directly
(dry_run=True logs/returns what would go).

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
