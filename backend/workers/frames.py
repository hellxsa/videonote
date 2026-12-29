"""Frames stage: TRANSCRIBING -> ANALYZING_FRAMES (WP-5).

Calls the engine facade ``engine.frames.extract`` (interval sampling +
best-effort scene-change detection) and registers ONE FRAMES artifact whose
meta carries the frame paths, count and the configured cap. Per-frame HTTP
serving is WP-8's job; the artifact row points at the gen/frames/ directory
and WP-8 will add the listing endpoint it needs.

Idempotency/resume: a ``gen/frames/.done`` marker written after a successful
run is the skip condition. Audio-only sources (mp3/wav/m4a/flac uploads and
any source whose extraction yields nothing) complete the stage with zero
frames, NO FRAMES artifact, and the marker written like any success — a
resume must not re-scan them.

DB discipline mirrors the transcribe stage: no session held during extraction.
"""
from __future__ import annotations

import logging
import threading
from pathlib import Path

from sqlalchemy.orm import Session

from backend.app import db as db_mod
from backend.app.models import ArtifactKind, Job
from backend.workers.common import (
    TERMINAL_STATUSES,
    is_audio_only,
    resolve_source_media,
    upsert_artifact,
)
from engine.config import JobConfig
from engine.frames import extract
from engine.vendor.exceptions.task import check_cancel

logger = logging.getLogger(__name__)

DONE_MARKER_NAME = ".done"
ZERO_FRAMES_MESSAGE = "audio-only source; no frames extracted"


def stage_frames(job_id: str, cfg: JobConfig, cancel_event: threading.Event) -> None:
    """Run the frames stage. Any exception -> the runner marks FAILED."""
    frames_dir = cfg.gen_dir / "frames"
    done_marker = frames_dir / DONE_MARKER_NAME

    with db_mod.SessionLocal() as session:
        job = session.get(Job, job_id)
        if job is None:
            logger.warning("frames stage: job %s not found; nothing to do", job_id)
            return
        if done_marker.exists():
            if job.status in TERMINAL_STATUSES:
                logger.info(
                    "frames stage: job %s is %s; nothing to do",
                    job_id,
                    job.status.value,
                )
                return
            logger.info("frames stage: job %s already done; skipping", job_id)
            _finish_from_disk(session, job, cfg, frames_dir)
            session.commit()
            check_cancel(cancel_event)
            return
        media = resolve_source_media(job, cfg)

    if is_audio_only(media):
        # Audio-only source: zero frames is the CORRECT outcome, not a
        # failure. Complete with a clear message; no FRAMES artifact.
        logger.info(
            "frames stage: job %s source is audio-only (%s); zero frames",
            job_id,
            media.name,
        )
        with db_mod.SessionLocal() as session:
            job = session.get(Job, job_id)
            if job is not None and job.status not in TERMINAL_STATUSES:
                job.status_message = ZERO_FRAMES_MESSAGE
                session.commit()
        _write_done_marker(frames_dir)
        check_cancel(cancel_event)
        return

    # Engine run OUTSIDE any DB session (WP-3 lesson).
    check_cancel(cancel_event)
    frames = extract(cfg, media, cancel_event)
    # Cancel may have landed mid-extraction: an interrupted run must NOT
    # register artifacts or write the done marker.
    check_cancel(cancel_event)

    with db_mod.SessionLocal() as session:
        job = session.get(Job, job_id)
        if job is None:
            return
        if job.status in TERMINAL_STATUSES:
            # The API cancelled (or a concurrent runner failed) the job while
            # extraction ran: the terminal row wins, no artifacts, no marker.
            logger.info(
                "frames stage: job %s reached %s during extraction; stopping",
                job_id,
                job.status.value,
            )
            return
        if frames:
            _register_frames_artifact(session, job, cfg, frames_dir, frames)
            job.status_message = f"frames extracted: {len(frames)}"
        else:
            # A video whose streams yielded nothing extracts like audio-only:
            # zero frames is a completed stage, not a failure.
            logger.warning(
                "frames stage: job %s extraction yielded no frames: %s",
                job_id,
                media,
            )
            job.status_message = ZERO_FRAMES_MESSAGE
        session.commit()
    # Marker AFTER the DB commit: a crash in between re-runs extraction
    # (deterministic frame names, existing files skipped) and upserts the row.
    _write_done_marker(frames_dir)
    logger.info("frames stage: job %s complete (%d frames)", job_id, len(frames))


def _write_done_marker(frames_dir: Path) -> None:
    frames_dir.mkdir(parents=True, exist_ok=True)
    (frames_dir / DONE_MARKER_NAME).write_text("ok\n", encoding="utf-8")


def _finish_from_disk(
    session: Session, job: Job, cfg: JobConfig, frames_dir: Path
) -> None:
    """Skip path: the done marker exists. Refresh the artifact from disk.

    Only when frames are actually on disk (the audio-only / zero-frame
    completion also writes the marker; there the status message from the
    completed run stays as it is).
    """
    frames = sorted(p for p in frames_dir.glob("*.jpg") if p.is_file())
    if not frames:
        return
    _register_frames_artifact(session, job, cfg, frames_dir, frames)
    job.status_message = f"frames extracted: {len(frames)}"


def _register_frames_artifact(
    session: Session,
    job: Job,
    cfg: JobConfig,
    frames_dir: Path,
    frames: list[Path],
) -> None:
    total = 0
    for frame in frames:
        try:
            total += frame.stat().st_size
        except OSError:
            continue
    meta = {
        "frames": [str(frame) for frame in frames],
        "count": len(frames),
        "max_frames": cfg.max_frames,
    }
    # The row points at the frames DIRECTORY: per-frame serving is WP-8's
    # endpoint, and the content endpoint 404s a directory until then.
    upsert_artifact(
        session,
        job.id,
        ArtifactKind.FRAMES,
        frames_dir.resolve(),
        "application/octet-stream",
        total,
        meta,
    )
