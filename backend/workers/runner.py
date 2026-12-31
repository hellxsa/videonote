"""Stage runner — the single RQ task that drives a job through the pipeline.

Design (WP-3 kickoff, docs/CONTRACTS.md state machine):

- ONE RQ task, ``process_job(job_id)``, walks an ordered list of stages. A
  stage is (name, from_status, to_status, fn). The runner finds the first
  stage whose ``from_status`` matches the job's current status, flips the
  status at stage START (legal edges for the chain
  PENDING->DOWNLOADING->TRANSCRIBING->ANALYZING_FRAMES->GENERATING_NOTE->
  GENERATING_PPT->DONE), then runs ``stage.fn(job_id, cfg, cancel_event)``.
- Resume: when no stage STARTS at the current status but a stage ENDS at it
  (``to_status``), that stage re-runs WITHOUT a status flip. This is crash
  recovery: a worker killed mid-stage leaves the job at ``to_status``; the
  orphan sweeper re-enqueues it and the (idempotent) stage re-runs. It also
  makes duplicate enqueues harmless.
- Short-lived DB sessions only — no session is held while stage work runs
  (lesson of commit f67d737: never hold a DB connection during long work).
- A cancel-watcher thread polls the job row every ~5s; on CANCELLED it sets
  the stage's cancel_event, and it touches ``updated_at`` every poll as a
  heartbeat so the sweeper never reclaims a job a live worker is working on.
- Stage exceptions: engine errors carry a stable ``code`` -> jobs.error_code
  (e.g. ``platform_unsupported``); anything else gets ``worker_error``.
  ``TaskCancelledError`` is quiet — the API owns the CANCELLED status.
- Terminal statuses (DONE/FAILED/CANCELLED) and unknown ids are no-ops.
- FINAL-STAGE COMPLETION (WP-6): when the LAST stage in STAGES finishes
  successfully, the job flips to DONE (a legal edge per the state machine;
  the sweeper then stops cycling it). The rule is generic — appending the
  WP-7 ppt stage simply moves it to GENERATING_PPT -> DONE. A final stage
  whose to_status has no legal DONE edge leaves the status alone.
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from backend.app import db as db_mod
from backend.app import queue as queue_mod
from backend.app.config import settings
from backend.app.models import Job, JobStatus, TransitionError
from backend.workers.config import build_job_config
from backend.workers.download import stage_download
from backend.workers.frames import stage_frames
from backend.workers.note import stage_note
from backend.workers.ppt import stage_ppt
from backend.workers.transcribe import stage_transcribe
from engine.config import JobConfig
from engine.vendor.exceptions.task import TaskCancelledError

logger = logging.getLogger(__name__)

TERMINAL_STATUSES = frozenset({JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELLED})

# Cancel watcher poll interval. The 30s cancellation bar (plan WP-3) needs
# poll + engine boundary checks well under 30s; 5s leaves ample headroom.
CANCEL_POLL_INTERVAL_S = 5.0

# Fallback for exceptions without a stable code attribute. Engine errors
# carry one (engine/errors.py); e.g. PlatformUnsupportedError.code ==
# "platform_unsupported" lands in jobs.error_code unchanged.
DEFAULT_ERROR_CODE = "worker_error"

# WP-9 friendly mapping for known engine/vendored failures: the raw
# exception detail stays in jobs.error_detail, while the job gets a stable
# error_code and a human-facing message (Chinese — the plan's single
# language UI) in status_message instead of a raw stack line.
YOUTUBE_BOT_CHECK_MARKER = "Sign in to confirm"
YOUTUBE_BOT_CHECK_MESSAGE = "YouTube 要求登录验证，暂时无法下载；请稍后重试或改用其他视频"

# LLM gateway unreachable: the vendored OpenAI-compatible client raises
# httpx's APIConnectionError straight through the note/ppt stages. Without
# this mapping the job shows "worker_error: APIConnectionError: Connection
# error." — cryptic for what is usually a stopped/unreachable gateway.
LLM_CONNECTION_ERROR_TYPES = frozenset(
    {"APIConnectionError", "ConnectError", "ConnectTimeout", "PoolTimeout"}
)
LLM_GATEWAY_MESSAGE = (
    "LLM 网关服务不可达（连接失败）。请确认网关服务已启动并可访问，"
    "然后重试本任务。"
)


def _friendly_failure(exc: BaseException) -> tuple[str, str] | None:
    """(error_code, human_message) for known failures, else None.

    yt-dlp's YouTube bot-check surfaces as a vendored DownloadError whose
    message contains "Sign in to confirm you're not a robot" — usually at
    the metadata pass, so it propagates through fetch_url unchanged (the
    vendored ytdlp_retry re-raises business errors immediately). Matched
    by class name + marker so the runner never imports yt_dlp directly.

    Only consulted for exceptions WITHOUT a stable ``code`` attribute: a
    coded engine error (engine/errors.py) always keeps its own code — the
    heuristic never shadows the engine's public contract.
    """
    if type(exc).__name__ == "DownloadError" and YOUTUBE_BOT_CHECK_MARKER in str(exc):
        return "youtube_bot_check", YOUTUBE_BOT_CHECK_MESSAGE
    if type(exc).__name__ in LLM_CONNECTION_ERROR_TYPES:
        return "llm_gateway_unavailable", LLM_GATEWAY_MESSAGE
    return None


@dataclass(frozen=True)
class Stage:
    """One pipeline stage. fn signature: (job_id, cfg, cancel_event) -> None."""

    name: str
    from_status: JobStatus
    to_status: JobStatus
    fn: Callable[[str, JobConfig, threading.Event], None]


# Work packages APPEND to this list (transcribe: WP-4, frames: WP-5, note: ->
# GENERATING_NOTE, ppt: -> GENERATING_PPT -> DONE); keep it a plain
# module-level constant so the order stays reviewable.
# WP-7 landed: ppt is now the final stage — the generic final-stage rule
# (_complete_final_stage) flips GENERATING_PPT -> DONE automatically.
STAGES: tuple[Stage, ...] = (
    Stage(
        name="download",
        from_status=JobStatus.PENDING,
        to_status=JobStatus.DOWNLOADING,
        fn=stage_download,
    ),
    Stage(
        name="transcribe",
        from_status=JobStatus.DOWNLOADING,
        to_status=JobStatus.TRANSCRIBING,
        fn=stage_transcribe,
    ),
    Stage(
        name="frames",
        from_status=JobStatus.TRANSCRIBING,
        to_status=JobStatus.ANALYZING_FRAMES,
        fn=stage_frames,
    ),
    Stage(
        name="note",
        from_status=JobStatus.ANALYZING_FRAMES,
        to_status=JobStatus.GENERATING_NOTE,
        fn=stage_note,
    ),
    Stage(
        name="ppt",
        from_status=JobStatus.GENERATING_NOTE,
        to_status=JobStatus.GENERATING_PPT,
        fn=stage_ppt,
    ),
)


def _find_stage(status: JobStatus) -> tuple[Stage | None, bool]:
    """Return (stage, is_resume) for the job's current status.

    A stage whose from_status == status starts fresh; a stage whose to_status
    == status re-runs without a status flip (crash recovery / duplicate
    enqueue). Stages match in list order; fresh starts win over resumes.
    """
    for stage in STAGES:
        if stage.from_status is status:
            return stage, False
    for stage in STAGES:
        if stage.to_status is status:
            return stage, True
    return None, False


def _claim(job_id: str) -> tuple[Stage, bool] | None:
    """Short session: load the job, resolve its stage, flip status at start."""
    with db_mod.SessionLocal() as session:
        job = session.get(Job, job_id)
        if job is None:
            logger.warning("process_job: job %s not found; ignoring", job_id)
            return None
        if job.status in TERMINAL_STATUSES:
            logger.info(
                "process_job: job %s is %s; nothing to do", job_id, job.status.value
            )
            return None
        stage, resume = _find_stage(job.status)
        if stage is None:
            # Parked at a status whose stage lands in a later WP: leave the
            # status alone and say so clearly.
            job.status_message = (
                f"no pipeline stage implemented for status '{job.status.value}' yet"
            )[:512]
            session.commit()
            logger.info("process_job: job %s parked at %s", job_id, job.status.value)
            return None
        if resume:
            logger.info(
                "process_job: job %s re-running stage '%s' (resume at %s)",
                job_id,
                stage.name,
                job.status.value,
            )
        else:
            job.set_status(stage.to_status, f"stage '{stage.name}' started")
            session.commit()
        return stage, resume


def _mark_failed(job_id: str, stage_name: str, exc: BaseException) -> None:
    """FAILED + stable error_code + truncated error_detail, in one commit."""
    with db_mod.SessionLocal() as session:
        job = session.get(Job, job_id)
        if job is None or job.status in TERMINAL_STATUSES:
            # The API may have cancelled concurrently: CANCELLED is the truth.
            return
        detail = f"{type(exc).__name__}: {exc}"[:512]
        code = getattr(exc, "code", None)
        if code is None:
            friendly = _friendly_failure(exc)
            if friendly is not None:
                code, status_message = friendly
            else:
                code = DEFAULT_ERROR_CODE
                status_message = f"stage '{stage_name}' failed: {detail}"
        else:
            status_message = f"stage '{stage_name}' failed: {detail}"
        try:
            job.set_status(JobStatus.FAILED, status_message)
        except TransitionError:
            logger.exception(
                "process_job: illegal FAILED transition for job %s", job_id
            )
            return
        job.error_code = code
        job.error_detail = detail
        session.commit()


def _touch(job_id: str) -> None:
    """Freshness marker after a stage run (sweeper bookkeeping).

    A job parked at a not-yet-implemented status stays "active"; touching
    updated_at here keeps the sweeper's re-enqueue cycle at the stale
    threshold instead of every sweep tick.
    """
    with db_mod.SessionLocal() as session:
        job = session.get(Job, job_id)
        if job is None or job.status in TERMINAL_STATUSES:
            return
        job.updated_at = datetime.now(UTC)
        session.commit()


def _cancel_watcher(
    job_id: str, cancel_event: threading.Event, stop_event: threading.Event
) -> None:
    """Poll the job row; set cancel_event on CANCELLED; heartbeat updated_at.

    Runs in its own thread for the duration of one stage. Touching
    ``updated_at`` every poll is the heartbeat: a live worker never looks
    stale to the orphan sweeper; a dead worker's job does (after the stale
    threshold) — exactly the crash-recovery signal.
    """
    interval = CANCEL_POLL_INTERVAL_S
    while not stop_event.wait(interval):
        try:
            with db_mod.SessionLocal() as session:
                job = session.get(Job, job_id)
                if job is None:
                    break
                job.updated_at = datetime.now(UTC)
                if job.status is JobStatus.CANCELLED:
                    session.commit()
                    logger.info(
                        "cancel watcher: job %s cancelled; stopping stage", job_id
                    )
                    cancel_event.set()
                    break
                session.commit()
        except Exception:
            # A DB blip must not kill the watcher: keep polling until stop.
            logger.exception("cancel watcher: poll failed for job %s", job_id)
    logger.debug("cancel watcher stopped for job %s", job_id)


def _complete_final_stage(job_id: str, stage: Stage) -> None:
    """Generic final-stage rule (WP-6): the last stage finished -> DONE.

    Called after ``stage.fn`` returns normally (this includes the idempotent
    skip path, so a job parked at a stage's to_status by a pre-rule run
    self-heals to DONE on its next re-run). Appending a later stage (WP-7's
    ppt) moves the rule to that stage automatically. If the state machine
    has no legal edge to DONE from the stage's to_status, the status is left
    alone (the machine wins; the job parks as before).
    """
    if not STAGES or stage is not STAGES[-1]:
        return
    with db_mod.SessionLocal() as session:
        job = session.get(Job, job_id)
        if job is None or job.status in TERMINAL_STATUSES:
            return
        try:
            job.set_status(JobStatus.DONE)
        except TransitionError:
            logger.info(
                "process_job: job %s finished final stage '%s' but %s -> DONE is "
                "not a legal edge; parking at %s",
                job_id,
                stage.name,
                job.status.value,
                job.status.value,
            )
            return
        session.commit()
        logger.info(
            "process_job: job %s reached DONE after final stage '%s'",
            job_id,
            stage.name,
        )


def _enqueue_next_stage(job_id: str, stage: Stage) -> None:
    """Chain the next stage right after a successful one.

    Stage transitions used to wait for the orphan sweeper's stale
    re-enqueue (STALE_AFTER_S = 300s, SWEEP_INTERVAL_S = 60s): up to ~6 min
    of dead time per stage, ~25 min for a full pipeline. The sweeper stays
    the crash-recovery backstop; duplicate enqueues are harmless
    (process_job is idempotent, and the freshly-touched row keeps the
    sweeper's stale/in-flight checks away). The chain relies on STAGES
    being contiguous (each stage's to_status == the next stage's
    from_status); a Redis blip here must never fail a completed stage —
    the sweeper reclaims the job at the next stale tick.

    The budget for the NEXT stage is resolved from its from_status (the
    job's status now) — see queue.STATUS_STAGE_TIMEOUTS.
    """
    try:
        queue_mod.enqueue_process_job(job_id, stage.to_status.value)
    except Exception:
        logger.exception(
            "process_job: chain enqueue failed for %s; sweeper will reclaim",
            job_id,
        )


def process_job(job_id: str) -> None:
    """RQ entry point (queued as backend.workers.tasks.process_job).

    Idempotent: terminal jobs and unknown ids are no-ops; duplicate enqueues
    re-run the matching stage, and stages are written to be re-runnable.
    """
    claimed = _claim(job_id)
    if claimed is None:
        return
    stage, _resume = claimed

    cancel_event = threading.Event()
    stop_watcher = threading.Event()
    watcher = threading.Thread(
        target=_cancel_watcher,
        args=(job_id, cancel_event, stop_watcher),
        name=f"cancel-watch-{job_id[:8]}",
        daemon=True,
    )
    watcher.start()
    try:
        cfg = build_job_config(settings.data_dir / "jobs" / job_id)
        cfg.job_dir.mkdir(parents=True, exist_ok=True)
        stage.fn(job_id, cfg, cancel_event)
        _complete_final_stage(job_id, stage)
        _enqueue_next_stage(job_id, stage)
        logger.info("process_job: job %s finished stage '%s'", job_id, stage.name)
    except TaskCancelledError:
        # The API owns CANCELLED; the stage stopped cooperatively. Quiet.
        logger.info("process_job: job %s cancelled during stage '%s'", job_id, stage.name)
    except Exception as exc:
        logger.exception("process_job: job %s failed in stage '%s'", job_id, stage.name)
        _mark_failed(job_id, stage.name, exc)
    finally:
        stop_watcher.set()
        watcher.join(timeout=2 * CANCEL_POLL_INTERVAL_S + 5)
        _touch(job_id)
