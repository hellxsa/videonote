"""Orphan sweeper tests: the stale query and the re-enqueue dispatch.

No Redis: queue.enqueue is monkeypatched (conftest enqueue_mock).
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from backend.app import db as db_mod
from backend.app.models import Job, JobStatus, SourceType, User
from backend.workers import sweeper
from backend.workers.sweeper import sweep_stale_jobs


def _add_job(session, user_id: str, status: JobStatus, updated_at: datetime, n: int) -> str:
    job = Job(
        user_id=user_id,
        source_type=SourceType.URL,
        source_ref=f"https://www.youtube.com/watch?v=stale{n}",
        platform="youtube",
        status=status,
        updated_at=updated_at,
    )
    session.add(job)
    session.flush()
    return job.id


def test_sweep_picks_only_stale_active_jobs(worker_db, enqueue_mock):
    now = datetime.now(UTC)
    old = now - timedelta(minutes=10)
    fresh = now - timedelta(minutes=1)
    with db_mod.SessionLocal() as s:
        user = User(email="sweeper@example.com", password_hash="x")
        s.add(user)
        s.flush()
        stale_pending = _add_job(s, user.id, JobStatus.PENDING, old, 1)
        stale_downloading = _add_job(s, user.id, JobStatus.DOWNLOADING, old, 2)
        stale_transcribing = _add_job(s, user.id, JobStatus.TRANSCRIBING, old, 3)
        fresh_pending = _add_job(s, user.id, JobStatus.PENDING, fresh, 4)
        done_old = _add_job(s, user.id, JobStatus.DONE, old, 5)
        cancelled_old = _add_job(s, user.id, JobStatus.CANCELLED, old, 6)
        failed_old = _add_job(s, user.id, JobStatus.FAILED, old, 7)
        s.commit()

    requeued = sweep_stale_jobs()

    assert set(requeued) == {stale_pending, stale_downloading, stale_transcribing}
    assert fresh_pending not in requeued
    assert {done_old, cancelled_old, failed_old}.isdisjoint(requeued)
    assert sorted(enqueue_mock) == sorted(
        [
            ("process_job", (stale_pending,), {}),
            ("process_job", (stale_downloading,), {}),
            ("process_job", (stale_transcribing,), {}),
        ]
    )


def test_sweep_survives_redis_failure(worker_db, monkeypatch):
    now = datetime.now(UTC)
    with db_mod.SessionLocal() as s:
        user = User(email="sweeper-down@example.com", password_hash="x")
        s.add(user)
        s.flush()
        _add_job(s, user.id, JobStatus.PENDING, now - timedelta(minutes=10), 1)
        s.commit()

    def boom(task, *args, **kwargs):
        raise ConnectionError("redis down")

    monkeypatch.setattr(sweeper.queue_mod, "enqueue", boom)
    # Must not raise; the next sweep retries.
    assert sweep_stale_jobs() == []


def test_sweep_constants_match_kickoff():
    assert sweeper.STALE_AFTER_S == 300  # stale threshold: 5 minutes
    assert sweeper.SWEEP_INTERVAL_S == 60  # sweep interval: 60 seconds
