"""Stage runner tests: stage matching, status flips, failure and cancel paths.

No network, no Redis: STAGES is monkeypatched with stub stage functions and
the DB is the per-test SQLite file from conftest. The WP-4 stage-selection
test runs the REAL STAGES with the engine facade stubbed inside the stage
module; the WP-5 counterparts live in test_worker_frames.py.
"""
from __future__ import annotations

import json
import threading
import time

import pytest

from backend.app import db as db_mod
from backend.app.models import Job, JobStatus
from backend.workers import runner
from backend.workers import transcribe as transcribe_mod
from backend.workers.runner import Stage
from engine.config import JobConfig
from engine.errors import EngineError
from engine.vendor.exceptions.task import TaskCancelledError
from engine.vendor.models.transcriber_model import TranscriptResult, TranscriptSegment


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


@pytest.fixture(autouse=True)
def _chain_enqueue_calls(monkeypatch):
    """The runner chains stages via queue.enqueue — keep tests Redis-free and
    record the calls (with kwargs: the stage-appropriate job_timeout) so
    chaining behaviour is assertable."""
    calls: list[tuple] = []

    def _fake_enqueue(task: str, *args, **kwargs) -> str:
        calls.append((task, args, kwargs))
        return "stub-rq-id"

    monkeypatch.setattr("backend.app.queue.enqueue", _fake_enqueue)
    return calls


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


# ---------------------------------------------------------------------------
# WP-4: the real STAGES list picks the transcribe stage for a DOWNLOADING
# job, with the engine facade stubbed inside the stage module (no model).
# The WP-5 counterparts (frames selection, resume, stage order) live in
# test_worker_frames.py, landing with that stage.
# ---------------------------------------------------------------------------


def _write_raw_media(job_id: str, data_dir, name: str = "media.mp4") -> None:
    raw = data_dir / "jobs" / job_id / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    (raw / name).write_bytes(b"media-bytes" * 16)


def _stub_transcribe(monkeypatch, *, raw=None):
    """Record (cfg, source) and write the three transcript artifacts."""
    seen: list[tuple] = []

    def fake_transcribe(cfg, source, cancel_event=None):
        seen.append((cfg, source))
        cfg.gen_dir.mkdir(parents=True, exist_ok=True)
        segments = [{"start": 0.0, "end": 1.0, "text": "hello"}]
        (cfg.gen_dir / "transcript.json").write_text(
            json.dumps({"language": "en", "full_text": "hello", "segments": segments}),
            encoding="utf-8",
        )
        (cfg.gen_dir / "transcript.srt").write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nhello\n", encoding="utf-8"
        )
        (cfg.gen_dir / "transcript.vtt").write_text(
            "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nhello\n", encoding="utf-8"
        )
        return TranscriptResult(
            language="en",
            full_text="hello",
            segments=[TranscriptSegment(start=0.0, end=1.0, text="hello")],
            raw=raw,
        )

    monkeypatch.setattr(transcribe_mod, "transcribe", fake_transcribe)
    return seen


def test_runner_picks_transcribe_for_downloading_job(make_job, monkeypatch, data_dir):
    job_id = make_job(status=JobStatus.DOWNLOADING)
    _write_raw_media(job_id, data_dir)
    seen = _stub_transcribe(
        monkeypatch, raw={"source": "platform_subtitles", "path": "x"}
    )

    runner.process_job(job_id)

    assert len(seen) == 1
    assert _get(job_id).status is JobStatus.TRANSCRIBING
    assert "transcription complete" in _get(job_id).status_message


def test_parked_downloading_job_with_transcript_skips_asr(
    make_job, monkeypatch, data_dir
):
    # The parked-corpus scenario: a job already at DOWNLOADING whose
    # transcript.json survived (crash after transcription, before frames).
    # Transcribe is picked fresh (flip) but skips the engine entirely.
    job_id = make_job(status=JobStatus.DOWNLOADING)
    _write_raw_media(job_id, data_dir)
    gen = data_dir / "jobs" / job_id / "gen"
    gen.mkdir(parents=True)
    (gen / "transcript.json").write_text(
        json.dumps(
            {
                "language": "en",
                "full_text": "hi",
                "segments": [{"start": 0.0, "end": 1.0, "text": "hi"}],
            }
        ),
        encoding="utf-8",
    )

    def boom(*args, **kwargs):
        raise AssertionError("engine must not run when transcript.json is valid")

    monkeypatch.setattr(transcribe_mod, "transcribe", boom)
    runner.process_job(job_id)

    assert _get(job_id).status is JobStatus.TRANSCRIBING
    # Skip path regenerated the missing siblings and registered all three.
    assert (gen / "transcript.srt").is_file()
    assert (gen / "transcript.vtt").is_file()


# --- WP-9 friendly error mapping -----------------------------------------


class DownloadError(Exception):
    """Stands in for yt_dlp.utils.DownloadError (matched by class name)."""


def test_youtube_bot_check_maps_to_friendly_code_and_message(make_job, monkeypatch):
    job_id = make_job()

    def fn(jid, cfg, cancel_event):
        raise DownloadError(
            "ERROR: [youtube] x7X-AbCdEf: Sign in to confirm you're not a bot. "
            "Use cookies to sign in."
        )

    _install_stage(monkeypatch, fn)
    runner.process_job(job_id)

    job = _get(job_id)
    assert job.status is JobStatus.FAILED
    assert job.error_code == "youtube_bot_check"
    # The human message replaces the raw stack line; the raw detail survives.
    assert job.status_message == runner.YOUTUBE_BOT_CHECK_MESSAGE
    assert "Sign in to confirm" in job.error_detail
    assert "DownloadError" in job.error_detail


def test_plain_download_error_stays_worker_error(make_job, monkeypatch):
    job_id = make_job()

    def fn(jid, cfg, cancel_event):
        raise DownloadError("HTTP error 403: forbidden")

    _install_stage(monkeypatch, fn)
    runner.process_job(job_id)

    job = _get(job_id)
    assert job.status is JobStatus.FAILED
    assert job.error_code == "worker_error"
    assert job.status_message.startswith("stage 'download' failed:")


class APIConnectionError(Exception):
    """Stands in for httpx.APIConnectionError (matched by class name)."""


def test_llm_gateway_connection_error_maps_to_friendly_code(make_job, monkeypatch):
    """2026-12-31: the note/ppt stages raise httpx's APIConnectionError
    straight through when the LLM gateway is down. Without the mapping the
    job shows a cryptic 'worker_error: APIConnectionError: Connection
    error.'; with it, a stable code + actionable Chinese message."""
    job_id = make_job()

    def fn(jid, cfg, cancel_event):
        raise APIConnectionError("Connection error.")

    _install_stage(monkeypatch, fn)
    runner.process_job(job_id)

    job = _get(job_id)
    assert job.status is JobStatus.FAILED
    assert job.error_code == "llm_gateway_unavailable"
    assert job.status_message == runner.LLM_GATEWAY_MESSAGE
    assert "APIConnectionError" in job.error_detail


def test_engine_error_takes_precedence_over_friendly_mapping(make_job, monkeypatch):
    """A coded engine error is not shadowed by the name/marker heuristic."""

    class DownloadError(EngineError):  # noqa: F811 - intentional name clash
        code = "platform_unsupported"

    job_id = make_job()

    def fn(jid, cfg, cancel_event):
        raise DownloadError("Sign in to confirm something unrelated")

    _install_stage(monkeypatch, fn)
    runner.process_job(job_id)

    job = _get(job_id)
    assert job.error_code == "platform_unsupported"


def test_successful_stage_chains_next_task(
    make_job, monkeypatch, data_dir, _chain_enqueue_calls
):
    """2026-12-31: a successful stage immediately enqueues the next
    process_job — stage transitions no longer wait for the sweeper's
    5-minute stale re-enqueue. The sweeper stays the crash-recovery
    backstop; this is the fast path."""
    job_id = make_job()
    seen = []

    def fn(jid, cfg, cancel_event):
        seen.append(jid)

    _install_stage(monkeypatch, fn)
    runner.process_job(job_id)

    assert seen == [job_id]
    # The next task is enqueued immediately, with the budget of the stage
    # that starts at the job's new status (downloading -> transcribe -> 7200s).
    assert _chain_enqueue_calls == [
        ("process_job", (job_id,), {"job_timeout": 7200})
    ]


def test_failed_stage_does_not_chain(
    make_job, monkeypatch, data_dir, _chain_enqueue_calls
):
    """A failed stage must not enqueue: the job is FAILED (terminal), and a
    chained task would be a no-op at best — keep the queue clean."""
    job_id = make_job()

    def fn(jid, cfg, cancel_event):
        raise RuntimeError("boom")

    _install_stage(monkeypatch, fn)
    runner.process_job(job_id)

    assert _get(job_id).status is JobStatus.FAILED
    assert _chain_enqueue_calls == []
