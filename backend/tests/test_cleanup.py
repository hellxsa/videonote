"""Artifact TTL cleanup (WP-9): age-based deletion of rows + job dirs.

VideoNote-MCP cleanup semantics are the contract: ONLY per-job artifacts
expire (DB row with cascading artifact rows, plus data/jobs/<id>). The
shared model cache (data/models) and data/config are never touched —
these tests assert that explicitly.
"""
from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta

from backend.app import cleanup
from backend.app import db as db_mod
from backend.app.config import settings
from backend.app.models import Artifact, ArtifactKind, Job, SourceType, User


def _seed_job(session, *, age_days: float, with_artifact: bool = True) -> str:
    user = User(email=f"ttl-{uuid.uuid4().hex[:12]}@example.com", password_hash="x")
    session.add(user)
    session.flush()
    job = Job(
        user_id=user.id,
        source_type=SourceType.URL,
        source_ref="https://www.youtube.com/watch?v=ttl",
        platform="youtube",
        created_at=datetime.now(UTC) - timedelta(days=age_days),
    )
    session.add(job)
    session.flush()
    if with_artifact:
        session.add(
            Artifact(
                job_id=job.id,
                kind=ArtifactKind.SRT,
                path="gen/transcript.srt",
                meta={},
                size_bytes=10,
            )
        )
    session.commit()
    return job.id


def _make_job_dir(data_dir, job_id: str) -> None:
    raw = data_dir / "jobs" / job_id / "raw"
    raw.mkdir(parents=True)
    (raw / "video.mp4").write_bytes(b"x" * 32)


def _age_path(path, age_s: float) -> None:
    """Backdate a path's mtime so age guards see it as old."""
    ts = datetime.now(UTC).timestamp() - age_s
    os.utime(path, (ts, ts))


def test_expired_job_row_artifacts_and_dir_deleted(worker_db, data_dir):
    with db_mod.SessionLocal() as s:
        job_id = _seed_job(s, age_days=31)
    _make_job_dir(data_dir, job_id)

    result = cleanup.cleanup_expired_jobs(ttl_days=30)

    assert result["deleted"] == [job_id]
    assert result["failed"] == []
    with db_mod.SessionLocal() as s:
        assert s.get(Job, job_id) is None
        assert (
            s.query(Artifact).filter(Artifact.job_id == job_id).first() is None
        ), "artifacts must cascade with the job row"
    assert not (data_dir / "jobs" / job_id).exists()


def test_fresh_job_kept(worker_db, data_dir):
    with db_mod.SessionLocal() as s:
        job_id = _seed_job(s, age_days=1)
    _make_job_dir(data_dir, job_id)

    result = cleanup.cleanup_expired_jobs(ttl_days=30)

    assert result["deleted"] == []
    with db_mod.SessionLocal() as s:
        assert s.get(Job, job_id) is not None
    assert (data_dir / "jobs" / job_id / "raw" / "video.mp4").is_file()


def test_boundary_age_not_expired(worker_db, data_dir):
    """Exactly at the TTL the job is still kept; strictly older goes."""
    with db_mod.SessionLocal() as s:
        fresh_edge = _seed_job(s, age_days=29.9)
        old_edge = _seed_job(s, age_days=30.1)
    _make_job_dir(data_dir, fresh_edge)
    _make_job_dir(data_dir, old_edge)

    result = cleanup.cleanup_expired_jobs(ttl_days=30)

    assert result["deleted"] == [old_edge]
    assert fresh_edge not in result["deleted"]


def test_ttl_zero_disables(worker_db, data_dir, monkeypatch):
    monkeypatch.setattr(settings, "artifact_ttl_days", 0)
    with db_mod.SessionLocal() as s:
        job_id = _seed_job(s, age_days=365)
    _make_job_dir(data_dir, job_id)

    result = cleanup.cleanup_expired_jobs()

    assert result["disabled"] is True
    with db_mod.SessionLocal() as s:
        assert s.get(Job, job_id) is not None
    assert (data_dir / "jobs" / job_id).is_dir()


def test_models_and_config_dirs_untouched(worker_db, data_dir):
    """VideoNote-MCP semantics: the shared cache and config survive cleanup."""
    with db_mod.SessionLocal() as s:
        job_id = _seed_job(s, age_days=31)
    _make_job_dir(data_dir, job_id)
    models_file = data_dir / "models" / "whisper" / "model.bin"
    config_file = data_dir / "config" / "settings.json"
    models_file.parent.mkdir(parents=True)
    config_file.parent.mkdir(parents=True)
    models_file.write_bytes(b"model-cache")
    config_file.write_bytes(b"{}")

    cleanup.cleanup_expired_jobs(ttl_days=30)

    assert models_file.is_file()
    assert config_file.is_file()


def test_dry_run_keeps_everything(worker_db, data_dir):
    with db_mod.SessionLocal() as s:
        job_id = _seed_job(s, age_days=31)
    _make_job_dir(data_dir, job_id)

    result = cleanup.cleanup_expired_jobs(ttl_days=30, dry_run=True)

    assert result["would_delete"] == [job_id]
    with db_mod.SessionLocal() as s:
        assert s.get(Job, job_id) is not None
    assert (data_dir / "jobs" / job_id / "raw" / "video.mp4").is_file()


# --- orphan job-dir sweep ----------------------------------------------------


def test_orphan_dir_without_row_swept(worker_db, data_dir):
    """A well-formed, aged job dir with no DB row is deleted."""
    orphan_id = uuid.uuid4().hex
    _make_job_dir(data_dir, orphan_id)
    _age_path(data_dir / "jobs" / orphan_id, 2 * 3600)

    result = cleanup.sweep_orphan_job_dirs()

    assert result["deleted"] == [orphan_id]
    assert result["failed"] == []
    assert not (data_dir / "jobs" / orphan_id).exists()


def test_fresh_orphan_dir_kept(worker_db, data_dir):
    """Creation-race guard: a young dir without a row is NOT deleted."""
    orphan_id = uuid.uuid4().hex
    _make_job_dir(data_dir, orphan_id)

    result = cleanup.sweep_orphan_job_dirs()

    assert result["deleted"] == []
    assert (data_dir / "jobs" / orphan_id / "raw" / "video.mp4").is_file()


def test_dir_with_row_never_swept(worker_db, data_dir):
    """The DB row is the source of truth: a live job's dir survives aging."""
    with db_mod.SessionLocal() as s:
        job_id = _seed_job(s, age_days=1)
    _make_job_dir(data_dir, job_id)
    _age_path(data_dir / "jobs" / job_id, 10 * 24 * 3600)

    result = cleanup.sweep_orphan_job_dirs()

    assert result["deleted"] == []
    assert (data_dir / "jobs" / job_id / "raw" / "video.mp4").is_file()


def test_non_job_id_dirs_never_swept(worker_db, data_dir):
    """Only 32-hex-named dirs are candidates; anything else is left alone."""
    stray = data_dir / "jobs" / "notes"
    stray.mkdir(parents=True)
    (stray / "keep.txt").write_text("x")
    _age_path(stray, 10 * 24 * 3600)

    result = cleanup.sweep_orphan_job_dirs()

    assert result["deleted"] == []
    assert result["scanned"] == 0
    assert (stray / "keep.txt").is_file()


def test_orphan_sweep_dry_run(worker_db, data_dir):
    orphan_id = uuid.uuid4().hex
    _make_job_dir(data_dir, orphan_id)
    _age_path(data_dir / "jobs" / orphan_id, 2 * 3600)

    result = cleanup.sweep_orphan_job_dirs(dry_run=True)

    assert result["would_delete"] == [orphan_id]
    assert (data_dir / "jobs" / orphan_id).is_dir()


def test_orphan_sweep_missing_jobs_dir_is_noop(worker_db, data_dir):
    """No data/jobs at all -> empty summary, no crash."""
    result = cleanup.sweep_orphan_job_dirs()
    assert result["scanned"] == 0
    assert result["deleted"] == []
