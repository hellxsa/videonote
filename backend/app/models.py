"""Core tables and the job state machine. Single source of truth.

Status changes go through Job.set_status only. The transition table below
is the one place legal moves are defined (docs/CONTRACTS.md).
"""
from __future__ import annotations

import enum
import uuid
from datetime import date, datetime

from sqlalchemy import (
    JSON,
    Date,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.app.db import Base


class SourceType(enum.StrEnum):
    UPLOAD = "upload"
    URL = "url"


class JobStatus(enum.StrEnum):
    PENDING = "pending"
    DOWNLOADING = "downloading"
    TRANSCRIBING = "transcribing"
    ANALYZING_FRAMES = "analyzing_frames"
    GENERATING_NOTE = "generating_note"
    GENERATING_PPT = "generating_ppt"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


ALLOWED_TRANSITIONS: dict[JobStatus, frozenset[JobStatus]] = {
    JobStatus.PENDING: frozenset({JobStatus.DOWNLOADING, JobStatus.FAILED, JobStatus.CANCELLED}),
    JobStatus.DOWNLOADING: frozenset(
        {JobStatus.TRANSCRIBING, JobStatus.FAILED, JobStatus.CANCELLED}
    ),
    JobStatus.TRANSCRIBING: frozenset(
        {
            JobStatus.ANALYZING_FRAMES,
            JobStatus.GENERATING_NOTE,
            JobStatus.FAILED,
            JobStatus.CANCELLED,
        }
    ),
    JobStatus.ANALYZING_FRAMES: frozenset(
        {
            JobStatus.GENERATING_NOTE,
            JobStatus.GENERATING_PPT,
            JobStatus.FAILED,
            JobStatus.CANCELLED,
        }
    ),
    JobStatus.GENERATING_NOTE: frozenset(
        {JobStatus.GENERATING_PPT, JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELLED}
    ),
    JobStatus.GENERATING_PPT: frozenset({JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELLED}),
    JobStatus.DONE: frozenset(),
    JobStatus.FAILED: frozenset({JobStatus.PENDING}),  # retry restarts the job
    JobStatus.CANCELLED: frozenset(),
}


class TransitionError(Exception):
    def __init__(self, frm: JobStatus, to: JobStatus) -> None:
        super().__init__(f"illegal job transition {frm.value} -> {to.value}")
        self.frm = frm
        self.to = to


class ArtifactKind(enum.StrEnum):
    TRANSCRIPT_JSON = "transcript_json"
    SRT = "srt"
    VTT = "vtt"
    NOTE_MD = "note_md"
    FRAMES = "frames"
    SLIDES_JSON = "slides_json"
    PPTX = "pptx"


def _uuid() -> str:
    return uuid.uuid4().hex


def _enum(values_cls: type[enum.Enum], length: int) -> Enum:
    return Enum(
        values_cls,
        native_enum=False,
        length=length,
        values_callable=lambda e: [m.value for m in e],
    )


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(256))
    quota_jobs: Mapped[int] = mapped_column(Integer, default=100)
    quota_used: Mapped[int] = mapped_column(Integer, default=0)
    # WP-9 daily quota period: the server-local date quota_used belongs to.
    # NULL (legacy rows from before the migration) means "no period yet" —
    # the next atomic deduction lazily resets quota_used and stamps today.
    # The reset itself happens inside the conditional UPDATE in jobs.py,
    # never as a separate read-then-write.
    quota_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    source_type: Mapped[SourceType] = mapped_column(_enum(SourceType, 16))
    # Sanitized URL (credentials stripped) or original file name. Never a secret.
    source_ref: Mapped[str] = mapped_column(String(512))
    platform: Mapped[str | None] = mapped_column(String(32), nullable=True)
    title: Mapped[str | None] = mapped_column(String(512), nullable=True)
    duration_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[JobStatus] = mapped_column(
        _enum(JobStatus, 32), default=JobStatus.PENDING, index=True
    )
    status_message: Mapped[str] = mapped_column(String(512), default="")
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    artifacts: Mapped[list[Artifact]] = relationship(
        back_populates="job", cascade="all, delete-orphan"
    )

    def set_status(self, to: JobStatus, message: str = "") -> None:
        """The only way job status changes. Illegal transitions raise."""
        if to not in ALLOWED_TRANSITIONS[self.status]:
            raise TransitionError(self.status, to)
        self.status = to
        if message:
            self.status_message = message[:512]


class Artifact(Base):
    __tablename__ = "artifacts"
    __table_args__ = (UniqueConstraint("job_id", "kind", name="uq_artifacts_job_kind"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    job_id: Mapped[str] = mapped_column(ForeignKey("jobs.id"), index=True)
    kind: Mapped[ArtifactKind] = mapped_column(_enum(ArtifactKind, 32))
    path: Mapped[str] = mapped_column(String(1024))
    mime: Mapped[str] = mapped_column(String(128), default="application/octet-stream")
    meta: Mapped[dict] = mapped_column(JSON, default=dict)
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    job: Mapped[Job] = relationship(back_populates="artifacts")


class LlmGatewayConfig(Base):
    """Singleton row (id=1): the LLM gateway settings editable from the UI.

    Overrides the env fallback (VNS_LLM_BASE_URL/API_KEY/MODEL) when complete
    (base_url AND api_key AND model all set); build_job_config resolves
    DB-first, env-second. The api_key is stored in plaintext for the MVP and
    is never returned in full by the API (masked view); encryption at rest is
    post-MVP hardening. Any logged-in user may edit (local-network MVP
    tradeoff, see docs/STATUS.md); the admin-token gate is the follow-up.
    """

    __tablename__ = "llm_gateway_config"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    base_url: Mapped[str] = mapped_column(String(512), default="")
    api_key: Mapped[str] = mapped_column(String(256), default="")
    model: Mapped[str] = mapped_column(String(256), default="")
    # Gateway context window (tokens); 131072 = 128k. The notes facade
    # derives the per-chunk input budget from it (engine.llm_base).
    max_context_tokens: Mapped[int] = mapped_column(Integer, default=131072)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
