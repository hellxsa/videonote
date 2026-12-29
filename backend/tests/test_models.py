"""State machine behavior. Users of the model observe transitions, not internals."""
from __future__ import annotations

import pytest

from backend.app.models import (
    ALLOWED_TRANSITIONS,
    Job,
    JobStatus,
    SourceType,
    TransitionError,
)


def _job(status: JobStatus = JobStatus.PENDING) -> Job:
    return Job(
        id="t" * 32,
        user_id="u" * 32,
        source_type=SourceType.URL,
        source_ref="https://example.com/watch?v=x",
        status=status,
    )


def test_legal_path_reaches_done():
    job = _job()
    for status in (
        JobStatus.DOWNLOADING,
        JobStatus.TRANSCRIBING,
        JobStatus.ANALYZING_FRAMES,
        JobStatus.GENERATING_NOTE,
        JobStatus.GENERATING_PPT,
        JobStatus.DONE,
    ):
        job.set_status(status)
    assert job.status is JobStatus.DONE


def test_illegal_transition_raises_and_does_not_mutate():
    job = _job()
    with pytest.raises(TransitionError):
        job.set_status(JobStatus.DONE)  # skipping every stage
    assert job.status is JobStatus.PENDING


def test_failed_can_retry_but_done_cannot_move():
    job = _job(JobStatus.FAILED)
    job.set_status(JobStatus.PENDING)
    assert job.status is JobStatus.PENDING

    done = _job(JobStatus.DONE)
    with pytest.raises(TransitionError):
        done.set_status(JobStatus.PENDING)


def test_transition_table_covers_every_status():
    for status in JobStatus:
        assert status in ALLOWED_TRANSITIONS
