"""Stage runner tests: stage matching, status flips, failure and cancel paths.

No network, no Redis: STAGES is monkeypatched with stub stage functions and
the DB is the per-test SQLite file from conftest.
"""
from __future__ import annotations

import threading
import time

import pytest

from backend.app import db as db_mod
from backend.app.models import Job, JobStatus
from backend.workers import runner
from backend.workers.runner import Stage
from engine.config import JobConfig
from engine.errors import EngineError
from engine.vendor.exceptions.task import TaskCancelledError


def _get(job_id: str) -> Job:
    with db_mod.SessionLocal() as s:
        job = s.get(Job, job_id)
        s.expunge(job)
        return job


def _set_status(job_id: str, status: JobStatus) -> None:
    with db_mod.SessionLocal() as s:
        job = s.get(Job, job_id)
        job.set_status(status)
        s.commit()


def _install_stage(monkeypatch, fn, from_status=JobStatus.PENDING, to_status=JobStatus.DOWNLOADING):
    monkeypatch.setattr(
        runner, "STAGES", (Stage("download", from_status, to_status, fn),)
    )


def test_happy_path_pending_to_downloading(make_job, monkeypatch, data_dir):
    job_id = make_job()
    seen: list[tuple[str, JobConfig, threading.Event]] = []

    def fn(jid, cfg, cancel_event):
        seen.append((jid, cfg, cancel_event))

    _install_stage(monkeypatch, fn)
    runner.process_job(job_id)

    assert len(seen) == 1
    jid, cfg, event = seen[0]
    assert jid == job_id
    assert isinstance(cfg, JobConfig)
    assert cfg.job_dir == data_dir / "jobs" / job_id
    assert not event.is_set()
    assert _get(job_id).status is JobStatus.DOWNLOADING


@pytest.mark.parametrize("status", [JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELLED])
def test_terminal_status_is_noop(make_job, monkeypatch, status):
    job_id = make_job(status=status)

    def fn(*args):
        raise AssertionError("stage must not run on a terminal job")

    _install_stage(monkeypatch, fn)
    runner.process_job(job_id)
    assert _get(job_id).status is status


def test_unknown_job_is_noop(worker_db, monkeypatch):
    def fn(*args):
        raise AssertionError("stage must not run for a missing job")

    _install_stage(monkeypatch, fn)
    runner.process_job("no-such-job")  # must not raise


def test_no_matching_stage_parks_with_clear_message(make_job, monkeypatch):
    job_id = make_job(status=JobStatus.TRANSCRIBING)

    def fn(*args):
        raise AssertionError("stage must not run when nothing matches")

    _install_stage(monkeypatch, fn)
    runner.process_job(job_id)

    job = _get(job_id)
    assert job.status is JobStatus.TRANSCRIBING
    assert "no pipeline stage" in job.status_message
    assert "transcribing" in job.status_message


def test_stage_exception_marks_failed_with_worker_error(make_job, monkeypatch):
    job_id = make_job()

    def fn(jid, cfg, cancel_event):
        raise RuntimeError("boom")

    _install_stage(monkeypatch, fn)
    runner.process_job(job_id)

    job = _get(job_id)
    assert job.status is JobStatus.FAILED
    assert job.error_code == "worker_error"
    assert "boom" in job.error_detail


def test_engine_error_code_lands_in_error_code(make_job, monkeypatch):
    job_id = make_job()

    def fn(jid, cfg, cancel_event):
        raise EngineError("platform not supported", code="platform_unsupported")

    _install_stage(monkeypatch, fn)
    runner.process_job(job_id)

    job = _get(job_id)
    assert job.status is JobStatus.FAILED
    assert job.error_code == "platform_unsupported"


def test_task_cancelled_keeps_cancelled_status(make_job, monkeypatch):
    job_id = make_job()

    def fn(jid, cfg, cancel_event):
        # The API cancels while the stage runs; the stage then stops
        # cooperatively. The runner must NOT overwrite CANCELLED with FAILED.
        with db_mod.SessionLocal() as s:
            job = s.get(Job, jid)
            job.set_status(JobStatus.CANCELLED, "Cancelled by user")
            s.commit()
        raise TaskCancelledError("stopped at boundary")

    _install_stage(monkeypatch, fn)
    runner.process_job(job_id)

    job = _get(job_id)
    assert job.status is JobStatus.CANCELLED
    assert job.error_code is None


def test_resume_reruns_stage_at_to_status_without_flip(make_job, monkeypatch):
    # A job parked at DOWNLOADING (crashed mid-stage, or a duplicate enqueue):
    # the download stage re-runs, but no illegal DOWNLOADING->DOWNLOADING flip.
    job_id = make_job(status=JobStatus.DOWNLOADING)
    seen: list[str] = []

    def fn(jid, cfg, cancel_event):
        seen.append(jid)

    _install_stage(monkeypatch, fn)
    runner.process_job(job_id)

    assert seen == [job_id]
    assert _get(job_id).status is JobStatus.DOWNLOADING


def test_cancel_watcher_sets_event_mid_stage(make_job, monkeypatch):
    job_id = make_job()
    monkeypatch.setattr(runner, "CANCEL_POLL_INTERVAL_S", 0.05)
    observed: dict[str, bool] = {}

    def fn(jid, cfg, cancel_event):
        # Stage blocks until the watcher sets the event (or 10s elapse).
        observed["woke"] = cancel_event.wait(10)
        observed["set"] = cancel_event.is_set()

    _install_stage(monkeypatch, fn)
    t = threading.Thread(target=runner.process_job, args=(job_id,))
    t.start()

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if _get(job_id).status is JobStatus.DOWNLOADING:
            break
        time.sleep(0.02)
    _set_status(job_id, JobStatus.CANCELLED)  # the API's cancel path
    t.join(timeout=10)

    assert not t.is_alive()  # graceful stop, no hang
    assert observed == {"woke": True, "set": True}
    assert _get(job_id).status is JobStatus.CANCELLED
