"""Transcribe stage: DOWNLOADING -> TRANSCRIBING (WP-4).

Calls the engine facade ``engine.transcribe.transcribe`` — subtitle-first
(it consumes the download stage's ``*.subtitles.json`` sidecar when present)
with ASR fallback — then registers the three transcript artifacts
(TRANSCRIPT_JSON, SRT, VTT), one row each per the (job, kind) unique
constraint.

Idempotency/resume (the runner may re-run this stage after a crash or a
duplicate enqueue):

- A valid ``gen/transcript.json`` (JSON object with a ``segments`` list) is
  the done-marker: the stage skips transcription entirely. Corrupt or empty
  files are NOT done — they re-run. An empty segments list IS valid (a
  silent/music-only source is a legitimate outcome; VideoNote-MCP semantics).
- A crash between the three atomic writes can leave srt/vtt missing; they
  are deterministic from the cached segments, so the skip path regenerates
  them instead of re-running transcription.
- Artifact rows are upserted on every path, so a crash between the engine
  write and the DB commit self-heals on the next run.

DB discipline (WP-3 lesson): no session is held while the engine runs —
source resolution and artifact registration each take a short session.
Engine errors propagate to the runner, which maps ``EngineError.code`` onto
jobs.error_code; ``TaskCancelledError`` is quiet (the API owns CANCELLED).
"""
from __future__ import annotations

import json
import logging
import threading
from pathlib import Path

from sqlalchemy.orm import Session

from backend.app import db as db_mod
from backend.app.models import ArtifactKind, Job, SourceType
from backend.workers.common import (
    TERMINAL_STATUSES,
    find_subtitles_sidecar,
    resolve_source_media,
    upsert_artifact,
)
from engine.config import JobConfig
from engine.download import DownloadResult
from engine.export.srt import to_srt
from engine.export.vtt import to_vtt
from engine.transcribe import transcribe
from engine.vendor.exceptions.task import check_cancel
from engine.vendor.utils.json_store import write_text_atomic

logger = logging.getLogger(__name__)

# One artifact row per transcript file. Absolute paths under the job dir: the
# API content endpoint's traversal guard requires the bytes to live inside
# the job's data dir. mime types follow the repo's text-artifact convention
# (text/plain, text/vtt; transcript.json uses the standard application/json).
_TRANSCRIPT_FILES: tuple[tuple[ArtifactKind, str, str], ...] = (
    (ArtifactKind.TRANSCRIPT_JSON, "transcript.json", "application/json"),
    (ArtifactKind.SRT, "transcript.srt", "text/plain"),
    (ArtifactKind.VTT, "transcript.vtt", "text/vtt"),
)


def stage_transcribe(
    job_id: str, cfg: JobConfig, cancel_event: threading.Event
) -> None:
    """Run the transcribe stage. Any exception -> the runner marks FAILED."""
    with db_mod.SessionLocal() as session:
        job = session.get(Job, job_id)
        if job is None:
            # Deleted underneath us: a deleted job must not resurrect.
            logger.warning("transcribe stage: job %s not found; nothing to do", job_id)
            return
        transcript_path = cfg.gen_dir / "transcript.json"
        if _transcript_done(transcript_path):
            if job.status in TERMINAL_STATUSES:
                logger.info(
                    "transcribe stage: job %s is %s; nothing to do",
                    job_id,
                    job.status.value,
                )
                return
            logger.info(
                "transcribe stage: job %s transcript already on disk; skipping",
                job_id,
            )
            _finish_cached_transcript(session, job, cfg)
            session.commit()
            check_cancel(cancel_event)
            return
        source = _resolve_source(job, cfg)

    # Engine run OUTSIDE any DB session (never hold a connection during long
    # work — commit f67d737 lesson). Subtitle-first is the engine's job: the
    # sidecar travels inside the DownloadResult.
    check_cancel(cancel_event)
    result = transcribe(cfg, source, cancel_event)
    # Cancel may have landed during the engine run: an interrupted run must
    # NOT register artifacts. The runner turns TaskCancelledError into a
    # quiet stop; the API owns the CANCELLED status.
    check_cancel(cancel_event)

    label = "subtitles" if _from_subtitles(result) else "asr"
    with db_mod.SessionLocal() as session:
        job = session.get(Job, job_id)
        if job is None:
            return
        if job.status in TERMINAL_STATUSES:
            # The API cancelled (or failed) the job while the engine ran:
            # the terminal row wins; never register artifacts for it.
            logger.info(
                "transcribe stage: job %s reached %s during the engine run; "
                "artifacts not registered",
                job_id,
                job.status.value,
            )
            return
        _register_transcript_artifacts(
            session,
            job,
            cfg,
            segments=len(result.segments),
            language=result.language,
            source=label,
        )
        job.status_message = (
            f"transcription complete ({len(result.segments)} segments, source={label})"
        )[:512]
        session.commit()
    logger.info(
        "transcribe stage: job %s complete (%d segments, source=%s)",
        job_id,
        len(result.segments),
        label,
    )


def _transcript_done(path: Path) -> bool:
    """True when transcript.json is valid JSON carrying a segments list.

    Corrupt/empty files are NOT done (a killed write can leave a partial
    file; write_text_atomic makes that rare, but resume must be safe). An
    empty segments list IS valid — silence is a real transcription outcome.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and isinstance(data.get("segments"), list)


def _resolve_source(job: Job, cfg: JobConfig) -> DownloadResult | Path:
    """Build the facade source argument from what the download stage left.

    URL jobs: media (+ optional subtitle sidecar) under raw/ -> a
    DownloadResult, so the engine applies subtitle-first. UPLOAD jobs:
    raw/<source_ref> directly, never a sidecar.
    """
    media = resolve_source_media(job, cfg)
    if job.source_type is SourceType.UPLOAD:
        return media
    sidecar = find_subtitles_sidecar(cfg.raw_dir)
    return DownloadResult(
        file_path=str(media),
        platform=job.platform or "unknown",
        title=job.title or "",
        duration_s=job.duration_s,
        subtitles_path=str(sidecar) if sidecar is not None else None,
    )


def _from_subtitles(result) -> bool:
    """Did the engine take the subtitle path? (engine sets raw.source for it.)"""
    raw = getattr(result, "raw", None)
    return isinstance(raw, dict) and raw.get("source") == "platform_subtitles"


def _finish_cached_transcript(session: Session, job: Job, cfg: JobConfig) -> None:
    """Skip path: transcript.json is valid; refresh siblings + artifact rows.

    Regenerates missing srt/vtt deterministically from the cached segments
    (crash between the three atomic writes) and upserts the artifact rows so
    a crash before registration self-heals.
    """
    transcript_path = cfg.gen_dir / "transcript.json"
    try:
        data = json.loads(transcript_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # _transcript_done just passed; treat as a fresh run rather than fail.
        logger.warning(
            "transcribe stage: job %s transcript vanished between checks", job.id
        )
        return
    segments = data["segments"]
    for name, render in (("transcript.srt", to_srt), ("transcript.vtt", to_vtt)):
        target = cfg.gen_dir / name
        if not target.is_file():
            logger.info(
                "transcribe stage: job %s regenerating missing %s from cache",
                job.id,
                name,
            )
            write_text_atomic(target, render(segments))
    _register_transcript_artifacts(
        session, job, cfg, segments=len(segments), source="cached", only_missing=True
    )
    # Keep a richer earlier message (source=subtitles|asr) when present; the
    # cached fallback is for crash-window resumes that never got one.
    if not job.status_message.startswith("transcription complete"):
        job.status_message = (
            f"transcription complete ({len(segments)} segments, source=cached)"
        )[:512]


def _register_transcript_artifacts(
    session: Session,
    job: Job,
    cfg: JobConfig,
    *,
    segments: int | None = None,
    language: str | None = None,
    source: str | None = None,
    only_missing: bool = False,
) -> None:
    """Register the three transcript artifact rows.

    only_missing (skip path): refresh only rows that vanished with the crash
    window, never clobber richer metadata a completed run already recorded.
    """
    for kind, name, mime in _TRANSCRIPT_FILES:
        path = (cfg.gen_dir / name).resolve()
        if not path.is_file():
            logger.warning(
                "transcribe stage: job %s expected artifact missing on disk: %s",
                job.id,
                path,
            )
            continue
        meta: dict = {}
        if kind is ArtifactKind.TRANSCRIPT_JSON:
            meta = {"segments": segments if segments is not None else 0}
            if language:
                meta["language"] = language
            if source:
                meta["source"] = source
        upsert_artifact(
            session,
            job.id,
            kind,
            path,
            mime,
            path.stat().st_size,
            meta,
            overwrite=not only_missing,
        )
