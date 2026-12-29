"""Download stage: PENDING -> DOWNLOADING (WP-3).

URL sources go through the engine facade ``engine.download.fetch_url``, which
owns platform detection, the media fetch into ``cfg.raw_dir`` and the
best-effort subtitle sidecar. ``PlatformUnsupportedError`` (stable code
``platform_unsupported``) propagates to the runner, which marks the job
FAILED — defense in depth behind the API's creation-time rejection.

UPLOAD sources are NOT re-processed: the API already wrote the raw file into
``data/jobs/<id>/raw/<filename>``. The stage validates it, marks the job
``platform="local"`` / ``title=source_ref`` and best-effort probes the
duration with ffprobe. ``fetch_url`` is deliberately NOT used for uploads:
its local branch converts the file to mp3 via LocalDownloader, and an
uploaded file must stay byte-identical.

Idempotency/resume: when a usable media file already exists under raw/,
the URL path skips fetch_url entirely (crash recovery re-runs this stage
without re-downloading). In-progress yt-dlp markers (.ytdl/.part/.temp),
subtitle sidecars (*.json) and cover images do not count as usable media.
"""
from __future__ import annotations

import logging
import subprocess
import threading
from pathlib import Path

from sqlalchemy.orm import Session

from backend.app import db as db_mod
from backend.app.models import Job, SourceType
from engine.config import JobConfig
from engine.download import fetch_url
from engine.errors import EngineError
from engine.vendor.exceptions.task import check_cancel

logger = logging.getLogger(__name__)


class UploadFileMissingError(EngineError):
    """Uploaded job whose raw file is missing or empty on disk.

    Stable code: ``upload_file_missing`` (the runner maps it onto
    jobs.error_code unchanged).
    """

    code = "upload_file_missing"


# ffprobe is best-effort metadata only: a probe failure (missing binary,
# unreadable container, timeout) must never fail an otherwise valid job.
FFPROBE_TIMEOUT_S = 30

_NOT_MEDIA_SUFFIXES = (
    ".ytdl",  # yt-dlp in-progress format file
    ".part",  # yt-dlp in-progress download
    ".temp",
    ".json",  # engine subtitle sidecar / manifest
    ".jpg",  # cover images written beside the media
    ".jpeg",
    ".png",
    ".webp",
)


def _usable_media_file(cfg: JobConfig) -> Path | None:
    """First non-empty file under raw/ that looks like finished source media.

    When this returns a path, the download stage skips fetch_url: the media
    is already on disk, so re-fetching would waste bandwidth and could
    clobber a good file.
    """
    raw_dir = cfg.raw_dir
    if not raw_dir.is_dir():
        return None
    for path in sorted(raw_dir.iterdir()):
        try:
            if not path.is_file() or path.stat().st_size == 0:
                continue
        except OSError:
            continue
        if path.name.lower().endswith(_NOT_MEDIA_SUFFIXES):
            continue
        return path
    return None


def _probe_duration_s(path: Path) -> float | None:
    """Duration in seconds via ffprobe. Best effort: None on any failure."""
    command = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(path),
    ]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=FFPROBE_TIMEOUT_S,
            check=True,
        )
        return float(completed.stdout.strip())
    except Exception as exc:  # duration is optional metadata, never fatal
        logger.warning("ffprobe duration failed for %s: %s", path, exc)
        return None


def stage_download(job_id: str, cfg: JobConfig, cancel_event: threading.Event) -> None:
    """Run the download stage. Any exception -> the runner marks FAILED."""
    with db_mod.SessionLocal() as session:
        job = session.get(Job, job_id)
        if job is None:
            # The runner claimed this job microseconds ago; the row vanishing
            # means it was deleted underneath us. Nothing to do, nothing to
            # fail (a deleted job must not resurrect as FAILED).
            logger.warning("download stage: job %s not found; nothing to do", job_id)
            return
        if job.source_type is SourceType.UPLOAD:
            _validate_upload(job, cfg, session)
        else:
            _download_url(job, cfg, cancel_event, session)
        # WP-3 parks jobs here: no stage starts at DOWNLOADING yet (WP-4 adds
        # transcribe). Say so clearly for the API/UI consumers.
        job.status_message = "download complete; transcription lands in WP-4"
        session.commit()
        # Stage boundary: if the API cancelled mid-stage, stop cooperatively.
        check_cancel(cancel_event)


def _download_url(
    job: Job, cfg: JobConfig, cancel_event: threading.Event, session: Session
) -> None:
    existing = _usable_media_file(cfg)
    if existing is not None:
        logger.info(
            "download stage: job %s media already on disk (%s); skipping fetch",
            job.id,
            existing,
        )
        if job.title is None:
            # Rare crash window: media landed but the metadata commit did not.
            # platform came from the API at creation; title/duration stay unset.
            logger.warning("download stage: job %s has media but no title metadata", job.id)
        return

    result = fetch_url(job.source_ref, cfg, cancel_event)
    job.platform = result.platform or job.platform
    job.title = result.title or job.title
    job.duration_s = result.duration_s
    session.commit()
    logger.info(
        "download stage: job %s downloaded %r (%s, %ss) -> %s",
        job.id,
        result.title,
        result.platform,
        result.duration_s,
        result.file_path,
    )


def _validate_upload(job: Job, cfg: JobConfig, session: Session) -> None:
    """Validate the API-written upload without touching its bytes."""
    source = (cfg.raw_dir / job.source_ref).resolve()
    raw_root = cfg.raw_dir.resolve()
    if (
        not source.is_relative_to(raw_root)
        or not source.is_file()
        or source.stat().st_size == 0
    ):
        raise UploadFileMissingError(
            f"uploaded raw file missing or empty: {cfg.raw_dir / job.source_ref}"
        )
    # Byte-identical by contract: no conversion, no rewrite, no fetch_url.
    job.platform = "local"
    job.title = job.source_ref
    job.duration_s = _probe_duration_s(source)
    session.commit()
    logger.info(
        "download stage: job %s upload validated (%s, duration=%s)",
        job.id,
        source.name,
        job.duration_s,
    )
