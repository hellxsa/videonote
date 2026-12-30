"""Note stage: ANALYZING_FRAMES -> GENERATING_NOTE (WP-6).

Calls the engine facade ``engine.notes.generate_note`` — transcript (+ frame
timeline as text) through the gateway LLM — writes ``gen/note.md`` and
registers the NOTE_MD artifact (absolute path under the job dir, mime
``text/markdown``, real size). The artifact meta carries the run's cost
baseline (chars, tokens incl. the reasoning split, call count, wall time,
model name) for WP-7's quota pricing.

Idempotency/resume: an existing NON-EMPTY ``gen/note.md`` is the done-marker
(the note stage has no separate ``.done`` file — the artifact IS the output).
Empty or whitespace-only files are NOT done (a killed write can leave one);
they re-run the LLM. Artifact rows are upserted on every path, so a crash
between the file write and the DB commit self-heals. Vendor checkpoints are
disabled in the facade for exactly this reason: one resume mechanism.

Frame timeline: the FRAMES artifact's meta (frame paths -> mm:ss filenames)
is passed to the facade, which injects it as TEXT context and guarantees the
``## 关键帧时间线`` section. Audio-only jobs have no FRAMES artifact -> the
facade writes the deterministic "无" section. The model is text-only; no
images ever go to the LLM.

Crash-recovery handoff: ANALYZING_FRAMES means "the frames stage started";
its ``gen/frames/.done`` marker means it COMPLETED. A job parked there with
no marker (worker died mid-extraction) gets the frames stage run FIRST here
(idempotent, status-agnostic) instead of silently generating a note with no
frames. With the marker present, note proceeds directly.

LLM not configured (``cfg.llm is None``): fail with the stable code
``llm_not_configured`` — a recorded job failure, not a crash.

DB discipline mirrors the transcribe/frames stages: no session held while
the LLM runs; terminal-status guard wins over artifact registration.
"""
from __future__ import annotations

import logging
import threading
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.app import db as db_mod
from backend.app.models import Artifact, ArtifactKind, Job
from backend.workers.common import TERMINAL_STATUSES, upsert_artifact
from backend.workers.frames import DONE_MARKER_NAME, stage_frames
from engine.config import JobConfig
from engine.errors import LLMNotConfiguredError
from engine.notes import NoteResult, generate_note
from engine.vendor.exceptions.task import check_cancel
from engine.vendor.utils.json_store import write_text_atomic

logger = logging.getLogger(__name__)

NOTE_MD_NAME = "note.md"
NOTE_MD_MIME = "text/markdown"


def stage_note(job_id: str, cfg: JobConfig, cancel_event: threading.Event) -> None:
    """Run the note stage. Any exception -> the runner marks FAILED."""
    note_path = cfg.gen_dir / NOTE_MD_NAME
    frames_marker = cfg.gen_dir / "frames" / DONE_MARKER_NAME
    if not _note_done(note_path) and not frames_marker.exists():
        # Frames-crash handoff: complete the frames stage first. stage_frames
        # is idempotent and never flips status (the runner owns that), so it
        # is safe to call mid-note-stage; cancellation propagates quietly.
        logger.info(
            "note stage: job %s has no frames done-marker; completing frames first",
            job_id,
        )
        stage_frames(job_id, cfg, cancel_event)

    with db_mod.SessionLocal() as session:
        job = session.get(Job, job_id)
        if job is None:
            logger.warning("note stage: job %s not found; nothing to do", job_id)
            return
        if _note_done(note_path):
            if job.status in TERMINAL_STATUSES:
                logger.info(
                    "note stage: job %s is %s; nothing to do",
                    job_id,
                    job.status.value,
                )
                return
            logger.info("note stage: job %s note already on disk; skipping", job_id)
            _finish_cached_note(session, job, cfg)
            session.commit()
            check_cancel(cancel_event)
            return
        if cfg.llm is None:
            # Stable, recorded failure — never a crash, never a silent skip.
            raise LLMNotConfiguredError(
                "LLM 网关未配置：需要 VNS_LLM_BASE_URL 与 VNS_LLM_API_KEY"
            )
        frames_meta = _load_frames_meta(session, job_id)
        title = job.title or ""

    # Engine run OUTSIDE any DB session (never hold a connection during long
    # work — WP-3 lesson). The LLM may take minutes; cancellation lands at
    # chunk/merge-group boundaries inside the facade.
    check_cancel(cancel_event)
    result = generate_note(
        cfg,
        cfg.gen_dir / "transcript.json",
        frames_meta,
        cancel_event,
        title=title,
    )
    # Cancel may have landed during the LLM run: an interrupted run must NOT
    # write note.md or register artifacts. The runner turns
    # TaskCancelledError into a quiet stop; the API owns the CANCELLED status.
    check_cancel(cancel_event)

    with db_mod.SessionLocal() as session:
        job = session.get(Job, job_id)
        if job is None:
            return
        if job.status in TERMINAL_STATUSES:
            # The API cancelled (or a concurrent runner failed) the job while
            # the LLM ran: the terminal row wins; no note, no artifact.
            logger.info(
                "note stage: job %s reached %s during the LLM run; note not written",
                job_id,
                job.status.value,
            )
            return
        write_text_atomic(note_path, result.markdown)
        upsert_artifact(
            session,
            job.id,
            ArtifactKind.NOTE_MD,
            note_path.resolve(),
            NOTE_MD_MIME,
            note_path.stat().st_size,
            _note_meta(cfg, result),
        )
        job.status_message = _completion_message(result)[:512]
        session.commit()
    logger.info(
        "note stage: job %s complete (%d chars, %s tokens, %.1fs, %d calls)",
        job_id,
        len(result.markdown),
        result.completion_tokens,
        result.wall_time_s,
        result.llm_calls,
    )


def _note_done(path: Path) -> bool:
    """True when gen/note.md exists and carries non-whitespace content.

    Markdown has no schema to validate, so "corrupt" here means empty or
    whitespace-only (a killed write can leave that); it re-runs the LLM.
    """
    try:
        return bool(path.read_text(encoding="utf-8").strip())
    except OSError:
        return False


def _load_frames_meta(session: Session, job_id: str) -> dict | None:
    """The FRAMES artifact's meta, or None when there is no FRAMES artifact.

    Audio-only jobs complete the frames stage with zero frames and NO
    artifact row -> None -> the facade writes the "无" timeline section.
    """
    row = session.scalar(
        select(Artifact).where(
            Artifact.job_id == job_id, Artifact.kind == ArtifactKind.FRAMES
        )
    )
    if row is None:
        return None
    meta = row.meta if isinstance(row.meta, dict) else {}
    frames = meta.get("frames")
    if not isinstance(frames, list) or not frames:
        return None
    return meta


def _finish_cached_note(session: Session, job: Job, cfg: JobConfig) -> None:
    """Skip path: note.md is on disk. Refresh the artifact row + message.

    The completed run's row keeps its rich stats meta (tokens/wall time are
    unknown on a resume); only a row that vanished with the crash window is
    recreated, with cached-source metadata.
    """
    note_path = cfg.gen_dir / NOTE_MD_NAME
    text = note_path.read_text(encoding="utf-8")  # _note_done just passed
    size = note_path.stat().st_size
    row = session.scalar(
        select(Artifact).where(
            Artifact.job_id == job.id, Artifact.kind == ArtifactKind.NOTE_MD
        )
    )
    if row is None:
        upsert_artifact(
            session,
            job.id,
            ArtifactKind.NOTE_MD,
            note_path.resolve(),
            NOTE_MD_MIME,
            size,
            {"chars": len(text.strip()), "source": "cached"},
        )
    tokens = None
    if row is not None and isinstance(row.meta, dict):
        tokens = row.meta.get("completion_tokens")
    chars = len(text.strip())
    if not job.status_message.startswith("note generated"):
        message = (
            f"note generated ({chars} chars, {tokens} tokens)"
            if isinstance(tokens, int)
            else f"note generated ({chars} chars)"
        )
        job.status_message = message[:512]


def _note_meta(cfg: JobConfig, result: NoteResult) -> dict:
    """Artifact meta: the cost baseline WP-7's quota pricing will use."""
    meta: dict = {
        "chars": len(result.markdown),
        "llm_calls": result.llm_calls,
        "wall_time_s": round(result.wall_time_s, 1),
    }
    for key, value in (
        ("prompt_tokens", result.prompt_tokens),
        ("completion_tokens", result.completion_tokens),
        ("reasoning_tokens", result.reasoning_tokens),
        ("total_tokens", result.total_tokens),
    ):
        if value is not None:
            meta[key] = value
    if cfg.llm is not None and cfg.llm.model:
        meta["model"] = cfg.llm.model
    return meta


def _completion_message(result: NoteResult) -> str:
    """Status message on completion: 'note generated (N chars, M tokens)'."""
    chars = len(result.markdown)
    if result.completion_tokens is not None:
        return f"note generated ({chars} chars, {result.completion_tokens} tokens)"
    return f"note generated ({chars} chars)"
