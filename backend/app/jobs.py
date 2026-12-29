"""Job creation and management API.

The web process stays thin: validate, persist, hand off to RQ. No ffmpeg,
ASR or LLM work ever happens in this module (docs/CONTRACTS.md).
"""
from __future__ import annotations

import shutil
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit, urlunsplit

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy.orm import Session

from backend.app import queue
from backend.app.auth import get_current_user
from backend.app.config import settings
from backend.app.db import get_session
from backend.app.models import Job, SourceType, User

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


def check_quota(user: User) -> None:
    if user.quota_used >= user.quota_jobs:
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
    user.quota_used = max(0, user.quota_used - 1)
    session.commit()
    if remove_files:
        shutil.rmtree(job_dir(job.id), ignore_errors=True)


class UrlJobRequest(BaseModel):
    url: str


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
    check_quota(user)

    job = Job(
        user_id=user.id,
        source_type=SourceType.URL,
        source_ref=sanitized_url,
        platform=platform,
    )
    user.quota_used += 1
    session.add(job)
    session.commit()  # job.id assigned; status defaults to PENDING

    ensure_job_dirs(job.id)
    try:
        queue.enqueue("process_job", job.id)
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
    check_quota(user)

    job = Job(user_id=user.id, source_type=SourceType.UPLOAD, source_ref=filename)
    user.quota_used += 1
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
        queue.enqueue("process_job", job.id)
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
