"""Per-stage job timeout budgets (2026-12-31).

The RQ default job timeout (180s) killed long-video transcriptions. Every
process_job dispatch now carries the budget of the stage that starts at the
job's current status. These tests pin the mapping and the fallback.
"""
from __future__ import annotations

import pytest

from backend.app import queue as queue_mod


@pytest.fixture()
def _capture_enqueue(monkeypatch):
    calls: list[tuple] = []

    def _fake_enqueue(task: str, *args, **kwargs) -> str:
        calls.append((task, args, kwargs))
        return "rq-job-id"

    monkeypatch.setattr(queue_mod, "enqueue", _fake_enqueue)
    return calls


def test_budget_follows_the_stage_starting_at_the_status(_capture_enqueue):
    queue_mod.enqueue_process_job("j1", "pending")
    queue_mod.enqueue_process_job("j2", "downloading")
    queue_mod.enqueue_process_job("j3", "transcribing")
    queue_mod.enqueue_process_job("j4", "analyzing_frames")
    queue_mod.enqueue_process_job("j5", "generating_note")

    assert _capture_enqueue == [
        ("process_job", ("j1",), {"job_timeout": 600}),
        ("process_job", ("j2",), {"job_timeout": 7200}),   # transcribe: long videos
        ("process_job", ("j3",), {"job_timeout": 900}),
        ("process_job", ("j4",), {"job_timeout": 3600}),   # note: slow local LLM
        ("process_job", ("j5",), {"job_timeout": 3600}),   # ppt
    ]


def test_unknown_or_missing_status_falls_back(_capture_enqueue):
    queue_mod.enqueue_process_job("j1", None)
    queue_mod.enqueue_process_job("j2", "some_future_status")

    assert all(kw == {"job_timeout": 600} for _, _, kw in _capture_enqueue)


def test_budgets_cover_every_active_status():
    """Every status the sweeper considers active must have an explicit
    budget — a missing entry would silently use the 600s fallback."""
    from backend.workers.sweeper import ACTIVE_STATUSES

    for status in ACTIVE_STATUSES:
        assert status.value in queue_mod.STATUS_STAGE_TIMEOUTS, status.value
