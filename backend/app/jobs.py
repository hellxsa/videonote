"""Job creation and management API.

The web process stays thin: validate, persist, hand off to RQ. No ffmpeg,
ASR or LLM work ever happens in this module (docs/CONTRACTS.md).
"""
from __future__ import annotations

import mimetypes
import re
import shutil
from datetime import date
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit, urlunsplit

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.orm import Session

from backend.app import queue
from backend.app.auth import get_current_user
from backend.app.config import settings
from backend.app.db import get_session
from backend.app.models import (
    Artifact,
    ArtifactKind,
    Job,
    JobStatus,
    SourceType,
    TransitionError,
    User,
)

router = APIRouter(prefix="/api/jobs", tags=["jobs"])

DbSession = Annotated[Session, Depends(get_session)]
CurrentUser = Annotated[User, Depends(get_current_user)]

MAX_URL_LENGTH = 512  # jobs.source_ref column width

# Platforms whose downloads require login state / signed requests. A public
# multi-user site cannot serve them; the plan (section 1) excludes them and
# the UI must explain why instead of failing silently.
_LOGIN_GATED_DOMAINS: dict[str, str] = {
    "douyin.com": "Douyin",
    "xiaohongshu.com": "Xiaohongshu",
    "kuaishou.com": "Kuaishou",
    "xiaoyuzhoufm.com": "Xiaoyuzhou",
    "tiktok.com": "TikTok",
}

_YOUTUBE_DOMAINS = ("youtube.com", "youtu.be")
_BILIBILI_DOMAINS = ("bilibili.com", "b23.tv")

# Accepted upload extensions (plan section 1: video + audio containers).
UPLOAD_EXTENSIONS = frozenset({"mp4", "mkv", "mov", "webm", "mp3", "wav", "m4a", "flac"})


def _host_matches(host: str, domain: str) -> bool:
    return host == domain or host.endswith(f".{domain}")


def _platform_unsupported(message: str) -> HTTPException:
    return HTTPException(
        status_code=422, detail={"code": "platform_unsupported", "message": message}
    )


def detect_platform(host: str) -> str:
    """Map a URL host to a platform id. Raises HTTPException(422) when the
    platform is login-gated, has no http(s) scheme, or is not whitelisted."""
    for domain, label in _LOGIN_GATED_DOMAINS.items():
        if _host_matches(host, domain):
            raise _platform_unsupported(
                f"{label} videos require a login session to download, which a public "
                "site cannot provide. Login-gated platforms are out of scope for "
                "the MVP; please use YouTube, Bilibili or a direct public link."
            )
    if any(_host_matches(host, d) for d in _YOUTUBE_DOMAINS):
        platform = "youtube"
    elif any(_host_matches(host, d) for d in _BILIBILI_DOMAINS):
        platform = "bilibili"
    else:
        platform = "generic"
    if platform not in settings.supported_url_platforms:
        raise _platform_unsupported(
            f"This site does not accept '{platform}' links right now."
        )
    return platform


def sanitize_url(raw_url: str) -> tuple[str, str]:
    """Strip userinfo credentials and resolve the platform.

    Returns (sanitized_url, platform). The sanitized URL is what gets stored
    in jobs.source_ref: embedded ``user:pass@`` credentials must never be
    persisted (models.py comment: "Never a secret").
    """
    url = raw_url.strip()
    if not url:
        raise HTTPException(
            status_code=422,
            detail={"code": "invalid_url", "message": "URL is empty."},
        )
    if len(url) > MAX_URL_LENGTH:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "invalid_url",
                "message": f"URL must be at most {MAX_URL_LENGTH} characters.",
            },
        )
    try:
        parts = urlsplit(url)
    except ValueError:
        raise _platform_unsupported("This does not look like a URL.") from None
    if parts.scheme not in ("http", "https"):
        raise _platform_unsupported(
            "Only http and https links are supported; other schemes cannot be fetched."
        )
    if not parts.netloc or not parts.hostname:
        raise _platform_unsupported("This link has no host; a public video URL is required.")
    netloc = parts.netloc
    if "@" in netloc:  # drop userinfo credentials before anything is stored
        netloc = netloc.rsplit("@", 1)[-1]
    sanitized = urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    platform = detect_platform(parts.hostname.lower())
    return sanitized, platform


def job_dir(job_id: str) -> Path:
    return settings.data_dir / "jobs" / job_id


def ensure_job_dirs(job_id: str) -> Path:
    base = job_dir(job_id)
    (base / "raw").mkdir(parents=True, exist_ok=True)
    (base / "gen").mkdir(parents=True, exist_ok=True)
    return base


def _quota_today():
    """The quota period key: the server's LOCAL date.

    MVP choice: no timezone table exists, so "today" is the server clock's
    date, not the user's. A user in another timezone sees the period roll
    at the server's midnight — documented deferral, not a bug.
    """
    return date.today()


# Statuses that count toward the per-user concurrent-job cap. Mirrors
# backend/workers/sweeper.ACTIVE_STATUSES (the web process deliberately
# does not import the worker package). Terminal statuses — DONE/FAILED/
# CANCELLED — do not count: the cap is about work in flight, not history.
ACTIVE_JOB_STATUSES = (
    JobStatus.PENDING,
    JobStatus.DOWNLOADING,
    JobStatus.TRANSCRIBING,
    JobStatus.ANALYZING_FRAMES,
    JobStatus.GENERATING_NOTE,
    JobStatus.GENERATING_PPT,
)


def check_concurrent_cap(session: Session, user: User) -> None:
    """Enforce settings.max_concurrent_jobs_per_user at job creation.

    Counts the user's jobs in ACTIVE_JOB_STATUSES; at the cap -> 429
    too_many_active_jobs (429, not 403: the condition clears on its own as
    jobs finish or are cancelled, so this is a "slow down" signal, not a
    policy verdict). Applied to the retry path too: retry re-enters an
    active status, so letting it bypass the cap would let a user hold more
    concurrent jobs than the limit allows.
    """
    cap = settings.max_concurrent_jobs_per_user
    active = session.scalar(
        select(func.count())
        .select_from(Job)
        .where(Job.user_id == user.id, Job.status.in_(ACTIVE_JOB_STATUSES))
    )
    if active >= cap:
        raise HTTPException(
            status_code=429,
            detail={
                "code": "too_many_active_jobs",
                "message": (
                    f"You already have {active} job(s) running (limit {cap}). "
                    "Wait for one to finish or cancel it before creating more."
                ),
            },
        )


def consume_quota(session: Session, user: User) -> None:
    """Atomic quota deduction with a lazy daily reset (WP-9).

    ONE conditional UPDATE — no read-then-write — so two concurrent
    creations cannot both pass at the cap (the race flagged in e6865de):

        UPDATE users SET
            quota_used = CASE WHEN <fresh period> THEN 1 ELSE quota_used + 1 END,
            quota_date = :today
         WHERE id = :uid
           AND ((<fresh period> AND quota_jobs > 0)
                OR (NOT <fresh period> AND quota_used < quota_jobs))

    <fresh period> is ``quota_date IS DISTINCT FROM :today`` (SQLAlchemy's
    is_distinct_from: NULL-safe on both PG and SQLite), which folds the
    daily reset into the same statement: a stale (or NULL) period resets
    quota_used to 0 and stamps today, then increments to 1. The
    ``quota_jobs > 0`` guard on the fresh branch keeps a zero-quota user
    (admin-revoked account) at 403 even when the period is new — a reset
    restores the allowance, it never creates one from nothing.

    Concurrency: the WHERE clause is evaluated against the row under its
    write lock. On PostgreSQL (READ COMMITTED) a second concurrent
    transaction blocks on the row lock, then RE-EVALUATES the predicate
    against the committed row and sees quota_used at the cap -> rowcount 0.
    SQLite serializes writers the same way. Either way exactly one request
    wins the last slot; the loser gets rowcount 0 -> 403 quota_exceeded.
    """
    today = _quota_today()
    fresh = User.quota_date.is_distinct_from(today)
    result = session.execute(
        update(User)
        .where(User.id == user.id)
        .where(
            or_(
                and_(fresh, User.quota_jobs > 0),
                and_(~fresh, User.quota_used < User.quota_jobs),
            )
        )
        .values(
            quota_used=case((fresh, 1), else_=User.quota_used + 1),
            quota_date=today,
        )
    )
    if result.rowcount == 0:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "quota_exceeded",
                "message": (
                    f"Job quota reached ({user.quota_jobs}). "
                    "Wait for running jobs to finish before creating more."
                ),
            },
        )


def discard_job(session: Session, user: User, job: Job, *, remove_files: bool) -> None:
    """Undo a job creation whose dispatch or ingest failed.

    The job row, its quota increment and (optionally) its data dir all go
    away, so the client can retry cleanly and no orphan state survives.
    """
    session.delete(job)
    # Refund the atomic deduction, but only within the same quota period:
    # if the day rolled over between deduction and refund, the new period
    # starts fresh and there is nothing to refund. Conditional decrement,
    # not an ORM assignment: the in-memory user row may be stale.
    session.execute(
        update(User)
        .where(
            User.id == user.id,
            User.quota_date == _quota_today(),
            User.quota_used > 0,
        )
        .values(quota_used=User.quota_used - 1)
    )
    session.commit()
    if remove_files:
        shutil.rmtree(job_dir(job.id), ignore_errors=True)


class UrlJobRequest(BaseModel):
    url: str


def _job_dict(job: Job) -> dict:
    return {
        "id": job.id,
        "source_type": job.source_type.value,
        "source_ref": job.source_ref,
        "platform": job.platform,
        "title": job.title,
        "duration_s": job.duration_s,
        "status": job.status.value,
        "status_message": job.status_message,
        "error_code": job.error_code,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "updated_at": job.updated_at.isoformat() if job.updated_at else None,
    }


def _get_owned_job(session: Session, job_id: str, user: User) -> Job:
    """Fetch a job by id, owner only.

    Non-owners get 404, never 403: job ids must not leak the existence of
    other users' jobs.
    """
    job = session.get(Job, job_id)
    if job is None or job.user_id != user.id:
        raise HTTPException(
            status_code=404,
            detail={"code": "job_not_found", "message": "Job not found."},
        )
    return job


_UPLOAD_CHUNK = 1024 * 1024


class _FileTooLarge(Exception):
    """Raised mid-stream when an upload passes settings.max_upload_bytes."""


def sanitize_filename(raw_name: str) -> str:
    """Reduce a client-supplied filename to a safe basename.

    Path separators (both styles) and control characters are removed, so
    ``../../etc/passwd.mp4`` can only ever land inside the job's raw/ dir as
    ``passwd.mp4``. The extension survives for the whitelist check.
    """
    name = raw_name.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(ch for ch in name if ch.isprintable())
    return name.strip()


@router.post("/url", status_code=201)
def create_url_job(
    body: UrlJobRequest, user: CurrentUser, session: DbSession
) -> dict:
    sanitized_url, platform = sanitize_url(body.url)
    check_concurrent_cap(session, user)
    consume_quota(session, user)

    job = Job(
        user_id=user.id,
        source_type=SourceType.URL,
        source_ref=sanitized_url,
        platform=platform,
    )
    session.add(job)
    session.commit()  # job.id assigned; status defaults to PENDING

    ensure_job_dirs(job.id)
    try:
        queue.enqueue_process_job(job.id, job.status.value)
    except Exception:
        # Design choice: the queue is the only thing that makes "work exists"
        # true. If enqueue fails the job would sit PENDING forever with no
        # worker ever claiming it, so we delete the row (and refund the quota)
        # and report 502 — nothing started, the client may retry safely.
        discard_job(session, user, job, remove_files=True)
        raise HTTPException(
            status_code=502,
            detail={
                "code": "queue_unavailable",
                "message": (
                    "The job queue is unavailable right now. "
                    "Nothing was started; please try again."
                ),
            },
        ) from None
    return {"job_id": job.id}


@router.get("")
def list_jobs(
    user: CurrentUser,
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict:
    """Own jobs, newest first."""
    rows = session.scalars(
        select(Job)
        .where(Job.user_id == user.id)
        .order_by(Job.created_at.desc(), Job.id.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    return {"items": [_job_dict(job) for job in rows], "limit": limit, "offset": offset}


@router.get("/{job_id}")
def get_job(job_id: str, user: CurrentUser, session: DbSession) -> dict:
    return _job_dict(_get_owned_job(session, job_id, user))


@router.post("/{job_id}/cancel")
def cancel_job(job_id: str, user: CurrentUser, session: DbSession) -> dict:
    job = _get_owned_job(session, job_id, user)
    # MVP cancel semantics: the API only flips the status through the state
    # machine. The worker (WP-3) checks job status at stage boundaries and
    # stops cooperatively (cancel_event); there is no Redis kill switch yet.
    try:
        job.set_status(JobStatus.CANCELLED, "Cancelled by user")
    except TransitionError:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "illegal_transition",
                "message": f"A job in status '{job.status.value}' cannot be cancelled.",
            },
        ) from None
    session.commit()
    return _job_dict(job)


@router.get("/{job_id}/artifacts")
def list_artifacts(job_id: str, user: CurrentUser, session: DbSession) -> dict:
    job = _get_owned_job(session, job_id, user)
    rows = session.scalars(
        select(Artifact).where(Artifact.job_id == job.id).order_by(Artifact.created_at)
    ).all()
    return {
        "items": [
            {
                "id": artifact.id,
                "kind": artifact.kind.value,
                "mime": artifact.mime,
                # WP-8: the results page reads per-kind meta from here —
                # FRAMES lists the frame files (gallery + per-frame endpoint),
                # PPTX/SLIDES_JSON carry slide count/theme/token usage.
                "meta": artifact.meta,
                "size_bytes": artifact.size_bytes,
                "created_at": (
                    artifact.created_at.isoformat() if artifact.created_at else None
                ),
                "download_url": f"/api/jobs/{job.id}/artifacts/{artifact.kind.value}/content",
            }
            for artifact in rows
        ]
    }


_UNSAFE_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def _note_download_filename(title: str | None) -> str:
    """Self-describing .md download name from the job title (2027-01-01).

    Non-ASCII is safe here: Starlette percent-encodes the filename into an
    RFC 5987 ``filename*=utf-8''`` disposition (verified on 1.11.2).
    """
    stem = _UNSAFE_FILENAME_CHARS.sub("_", (title or "").strip()).strip(" ._")[:120]
    return f"{stem or 'note'}.md"


@router.get("/{job_id}/artifacts/{kind}/content")
def artifact_content(job_id: str, kind: ArtifactKind, user: CurrentUser, session: DbSession):
    job = _get_owned_job(session, job_id, user)
    artifact = session.scalar(
        select(Artifact).where(Artifact.job_id == job.id, Artifact.kind == kind)
    )
    if artifact is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "artifact_not_found", "message": "This artifact does not exist yet."},
        )

    base = job_dir(job.id).resolve()
    stored = Path(artifact.path)
    candidate = stored if stored.is_absolute() else base / stored
    resolved = candidate.resolve()
    # Path traversal guard: whatever is in the row, the bytes served must
    # live inside this job's data dir. A swapped/absolute path gets 400.
    if not resolved.is_relative_to(base):
        raise HTTPException(
            status_code=400,
            detail={
                "code": "path_forbidden",
                "message": "Artifact path points outside the job directory.",
            },
        )
    if not resolved.is_file():
        raise HTTPException(
            status_code=404,
            detail={
                "code": "artifact_missing",
                "message": "Artifact file is not on disk yet.",
            },
        )
    if kind is ArtifactKind.PPTX:
        # The deck is a download artifact: force an attachment disposition
        # instead of letting browsers try to render it inline.
        return FileResponse(resolved, media_type=artifact.mime, filename=resolved.name)
    if kind is ArtifactKind.NOTE_MD:
        # 2027-01-01 (user request): notes export as .md documents —
        # attachment disposition with the job title as the filename, so the
        # downloaded file is self-describing. fetch() consumers (the note tab)
        # read the body regardless of the disposition.
        return FileResponse(
            resolved,
            media_type=artifact.mime,
            filename=_note_download_filename(job.title),
        )
    return FileResponse(resolved, media_type=artifact.mime)


# --- WP-8 additions: per-frame serving and Range-capable source media ------
# Both exist for the results page: the frame gallery needs individual
# images (the FRAMES artifact row points at the directory, per-frame
# serving was deferred to WP-8 by WP-4/WP-5) and the transcript-tab
# player needs byte ranges to seek (FileResponse ignores Range).

_FRAMES_SUBDIR = Path("gen") / "frames"

# Suffixes that never count as source media (mirrors workers/common.py
# NOT_MEDIA_SUFFIXES: in-progress markers, subtitle sidecars, cover images).
_MEDIA_SKIP_SUFFIXES = (".ytdl", ".part", ".temp", ".json", ".jpg", ".jpeg", ".png", ".webp")

# Video containers win over audio when raw/ holds several finished files
# (mirrors workers/common.py VIDEO_SUFFIXES).
_MEDIA_VIDEO_SUFFIXES = frozenset(
    {
        ".mp4", ".mkv", ".webm", ".mov", ".m4v",
        ".avi", ".flv", ".ts", ".mpg", ".mpeg", ".wmv", ".3gp",
    }
)

def _safe_basename(name: str) -> str | None:
    """A plain printable basename, or None when the value tries to escape.

    Path separators (both styles) reject the name outright instead of being
    stripped: a client-supplied frame name has nothing worth salvaging, and
    refusing keeps the containment check below the only defense, not a
    convenience.
    """
    if not name or not name.isprintable():
        return None
    if "/" in name or "\\" in name or name in (".", ".."):
        return None
    return name


def _resolve_under(base: Path, candidate: Path) -> Path | None:
    """Resolve ``candidate``, keeping it only when it stays inside ``base``."""
    resolved = candidate.resolve()
    return resolved if resolved.is_relative_to(base) else None


@router.get("/{job_id}/frames/{filename}")
def get_frame(job_id: str, filename: str, user: CurrentUser, session: DbSession):
    """Serve one keyframe image from gen/frames/ (owner only).

    Same traversal-guard style as the artifact content endpoint: whatever
    name arrives, the bytes served must live inside this job's frames dir.
    Only ``.jpg`` files are served (the dir also holds a ``.done`` marker).
    """
    job = _get_owned_job(session, job_id, user)
    name = _safe_basename(filename)
    if name is None:
        raise HTTPException(
            status_code=400,
            detail={"code": "path_forbidden", "message": "Frame name must be a plain file name."},
        )
    base = (job_dir(job.id) / _FRAMES_SUBDIR).resolve()
    candidate = _resolve_under(base, base / name)
    if candidate is None:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "path_forbidden",
                "message": "Frame path points outside the job directory.",
            },
        )
    if candidate.suffix.lower() != ".jpg" or not candidate.is_file():
        raise HTTPException(
            status_code=404,
            detail={"code": "artifact_missing", "message": "Frame file is not on disk."},
        )
    return FileResponse(candidate, media_type="image/jpeg")


def _source_media_path(job: Job) -> Path | None:
    """The raw source media file for a job, or None when nothing is usable.

    UPLOAD: the API-written file under raw/<source_ref>. URL: the best
    finished file the download stage left under raw/ (video preferred).
    Mirrors backend/workers/common.resolve_source_media without importing
    the worker package into the web process.
    """
    raw_dir = job_dir(job.id) / "raw"
    if job.source_type is SourceType.UPLOAD:
        name = sanitize_filename(job.source_ref)
        candidate = raw_dir / name if name else None
        return candidate if candidate is not None and candidate.is_file() else None
    if not raw_dir.is_dir():
        return None
    candidates: list[Path] = []
    for path in sorted(raw_dir.iterdir()):
        try:
            if not path.is_file() or path.stat().st_size == 0:
                continue
        except OSError:
            continue
        if path.name.lower().endswith(_MEDIA_SKIP_SUFFIXES):
            continue
        candidates.append(path)
    for path in candidates:
        if path.suffix.lower() in _MEDIA_VIDEO_SUFFIXES:
            return path
    return candidates[0] if candidates else None


@router.get("/{job_id}/media")
def get_job_media(job_id: str, user: CurrentUser, session: DbSession):
    """Raw source media for the transcript-tab player (owner only).

    The <video> element seeks via HTTP byte ranges. Starlette's FileResponse
    (the locked 1.x line) implements the RFC 9110 section 14 range pattern
    itself — single 206, multipart 206, 416 with Content-Range, If-Range —
    so this endpoint adds only the ownership check and the path-under-job-dir
    guard, not hand-rolled range parsing.
    """
    job = _get_owned_job(session, job_id, user)
    media = _source_media_path(job)
    if media is None:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "media_not_found",
                "message": "No source media on disk for this job.",
            },
        )
    base = job_dir(job.id).resolve()
    resolved = _resolve_under(base, media)
    if resolved is None:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "path_forbidden",
                "message": "Media path points outside the job directory.",
            },
        )
    media_type = mimetypes.guess_type(resolved.name)[0] or "application/octet-stream"
    # FileResponse sets Accept-Ranges: bytes and serves Range requests as
    # 206/multipart-206 on its own; 400 on malformed, 416 on unsatisfiable.
    return FileResponse(resolved, media_type=media_type)


@router.post("/{job_id}/retry")
def retry_job(job_id: str, user: CurrentUser, session: DbSession) -> dict:
    job = _get_owned_job(session, job_id, user)
    if job.status is not JobStatus.FAILED:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "illegal_transition",
                "message": f"Only failed jobs can be retried (job is '{job.status.value}').",
            },
        )
    # Retry re-enters an active status: hold the same cap as creation so a
    # user cannot stack more concurrent jobs than the limit allows.
    check_concurrent_cap(session, user)
    # A retry supersedes the previous failure: stale error fields would
    # otherwise linger on a job that may well complete (2027-01-01 —
    # observed: done jobs still carrying llm_gateway_unavailable).
    job.error_code = None
    job.error_detail = None
    job.set_status(JobStatus.PENDING, "Retried by user")
    session.flush()
    try:
        queue.enqueue_process_job(job.id, job.status.value)
    except Exception:
        # Dispatch failed: roll the status back to FAILED so the job stays
        # retryable instead of sitting PENDING with no worker ever claiming it.
        session.rollback()
        raise HTTPException(
            status_code=502,
            detail={
                "code": "queue_unavailable",
                "message": (
                    "The job queue is unavailable right now. "
                    "Nothing was started; please try again."
                ),
            },
        ) from None
    session.commit()
    return _job_dict(job)


@router.post("/upload", status_code=201)
async def create_upload_job(
    file: Annotated[UploadFile, File()], user: CurrentUser, session: DbSession
) -> dict:
    filename = sanitize_filename(file.filename or "")
    if not filename:
        raise HTTPException(
            status_code=422,
            detail={"code": "invalid_filename", "message": "The upload has no usable file name."},
        )
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext not in UPLOAD_EXTENSIONS:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "unsupported_extension",
                "message": (
                    f"File type '.{ext}' is not supported. Allowed: "
                    + ", ".join(sorted(UPLOAD_EXTENSIONS))
                    + "."
                ),
            },
    )
    check_concurrent_cap(session, user)
    consume_quota(session, user)

    job = Job(user_id=user.id, source_type=SourceType.UPLOAD, source_ref=filename)
    session.add(job)
    session.commit()

    base = ensure_job_dirs(job.id)
    dest = base / "raw" / filename
    total = 0
    try:
        # Stream to disk in chunks, enforcing the byte cap WHILE streaming:
        # an oversized upload is aborted mid-flight, never fully buffered.
        with dest.open("wb") as out:
            while chunk := await file.read(_UPLOAD_CHUNK):
                total += len(chunk)
                if total > settings.max_upload_bytes:
                    raise _FileTooLarge()
                out.write(chunk)
    except _FileTooLarge:
        # Same design choice as the URL path: a job that never made it to
        # the queue must not survive. Partial file, dirs, row and quota go.
        discard_job(session, user, job, remove_files=True)
        raise HTTPException(
            status_code=413,
            detail={
                "code": "file_too_large",
                "message": f"File exceeds the {settings.max_upload_bytes} byte upload limit.",
            },
        ) from None

    try:
        queue.enqueue_process_job(job.id, job.status.value)
    except Exception:
        discard_job(session, user, job, remove_files=True)
        raise HTTPException(
            status_code=502,
            detail={
                "code": "queue_unavailable",
                "message": (
                    "The job queue is unavailable right now. "
                    "Nothing was started; please try again."
                ),
            },
        ) from None
    return {"job_id": job.id}
