"""Shared helpers for the transcribe (WP-4) and frames (WP-5) stages.

Source-media resolution mirrors the download stage's usability rules (skip
in-progress markers, subtitle sidecars, cover images, empty files) plus a
video preference — the frames stage needs a video stream when the source has
one — and the artifact upsert keeps the (job, kind) unique constraint happy
across resume runs.
"""
from __future__ import annotations

import logging
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.app.models import Artifact, ArtifactKind, Job, JobStatus, SourceType
from backend.workers.download import UploadFileMissingError
from engine.config import JobConfig
from engine.errors import EngineError

logger = logging.getLogger(__name__)

# Terminal statuses: a stage that finds the job here (the API cancelled or a
# concurrent runner failed it mid-stage) must not register artifacts or
# overwrite the terminal row's message.
TERMINAL_STATUSES = frozenset(
    {JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELLED}
)

# Suffixes that never count as finished source media (same exclusions as the
# download stage's _usable_media_file: in-progress markers, the engine
# subtitle sidecar, cover images).
NOT_MEDIA_SUFFIXES = (
    ".ytdl",
    ".part",
    ".temp",
    ".json",
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
)

# Audio-only containers/formats: frame extraction can never yield frames from
# these (plan WP-5: complete the stage with zero frames, no FRAMES artifact).
AUDIO_ONLY_SUFFIXES = frozenset(
    {
        ".mp3",
        ".wav",
        ".m4a",
        ".flac",
        ".ogg",
        ".oga",
        ".opus",
        ".aac",
        ".wma",
        ".aiff",
        ".aif",
        ".m4b",
    }
)

VIDEO_SUFFIXES = frozenset(
    {
        ".mp4",
        ".mkv",
        ".webm",
        ".mov",
        ".m4v",
        ".avi",
        ".flv",
        ".ts",
        ".mpg",
        ".mpeg",
        ".wmv",
        ".3gp",
    }
)


def find_media_file(raw_dir: Path) -> Path | None:
    """Best finished source media under raw/, video preferred over audio.

    Returns None when raw/ holds nothing usable (the download stage should
    have run first; callers decide how to fail).
    """
    if not raw_dir.is_dir():
        return None
    candidates: list[Path] = []
    for path in sorted(raw_dir.iterdir()):
        try:
            if not path.is_file() or path.stat().st_size == 0:
                continue
        except OSError:
            continue
        if path.name.lower().endswith(NOT_MEDIA_SUFFIXES):
            continue
        candidates.append(path)
    for path in candidates:
        if path.suffix.lower() in VIDEO_SUFFIXES:
            return path
    return candidates[0] if candidates else None


def find_subtitles_sidecar(raw_dir: Path) -> Path | None:
    """The download stage's platform subtitle sidecar (``*.subtitles.json``).

    The download stage does not persist the sidecar path on the job row, so
    later stages rediscover it by convention (engine/download.py writes
    ``{video_id}.subtitles.json`` under raw/).
    """
    if not raw_dir.is_dir():
        return None
    for path in sorted(raw_dir.glob("*.subtitles.json")):
        try:
            if path.is_file() and path.stat().st_size > 0:
                return path
        except OSError:
            continue
    return None


def is_audio_only(path: Path) -> bool:
    return path.suffix.lower() in AUDIO_ONLY_SUFFIXES


def resolve_source_media(job: Job, cfg: JobConfig) -> Path:
    """The source media path for one job.

    UPLOAD: the API-written file under raw/<source_ref> (traversal-guarded,
    same rules as the download stage). URL: the best finished media file the
    download stage left under raw/ (video preferred). Raises
    ``UploadFileMissingError`` (stable code ``upload_file_missing``) for a
    missing upload and ``EngineError`` code ``media_missing`` when a URL job
    has no media on disk.
    """
    if job.source_type is SourceType.UPLOAD:
        path = (cfg.raw_dir / job.source_ref).resolve()
        raw_root = cfg.raw_dir.resolve()
        if (
            not path.is_relative_to(raw_root)
            or not path.is_file()
            or path.stat().st_size == 0
        ):
            raise UploadFileMissingError(
                f"uploaded raw file missing or empty: {cfg.raw_dir / job.source_ref}"
            )
        return path
    media = find_media_file(cfg.raw_dir)
    if media is None:
        raise EngineError(
            f"source media not found under {cfg.raw_dir} after download",
            code="media_missing",
        )
    return media


def upsert_artifact(
    session: Session,
    job_id: str,
    kind: ArtifactKind,
    path: Path,
    mime: str,
    size_bytes: int,
    meta: dict | None = None,
    *,
    overwrite: bool = True,
) -> Artifact:
    """Insert-or-update the single artifact row for (job, kind).

    The unique constraint (uq_artifacts_job_kind) means one row per job+kind;
    resume paths must refresh it, never create duplicates. ``overwrite=False``
    leaves an existing row untouched (crash-window recovery that must not
    clobber richer metadata a completed run recorded).
    """
    row = session.scalar(
        select(Artifact).where(Artifact.job_id == job_id, Artifact.kind == kind)
    )
    if row is not None:
        if not overwrite:
            return row
    else:
        row = Artifact(job_id=job_id, kind=kind)
        session.add(row)
    row.path = str(path)
    row.mime = mime
    row.size_bytes = size_bytes
    row.meta = meta if meta is not None else {}
    return row
