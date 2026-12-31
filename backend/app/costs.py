"""Internal cost-stats endpoint (WP-9 hardening).

GET /api/admin/stats is the JSON surface for cost/ops visibility: jobs by
status, artifact counts by kind, total LLM token usage + wall times from
artifact meta, and storage bytes under data/jobs. The visual panel from
the plan is a documented deferral — this JSON is the internal surface
for now; a dashboard can read it later without schema churn.

Auth: X-Admin-Token header must equal settings.admin_token. When the
setting is EMPTY the endpoint 404s (disabled — a 404 does not confirm
that an admin surface exists at all); a wrong/missing token against a
configured surface is 401. The token is a secret: never logged, never
echoed in a response body.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.app.config import settings
from backend.app.db import get_session
from backend.app.models import Artifact, ArtifactKind, Job

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/admin", tags=["admin"])

DbSession = Annotated[Session, Depends(get_session)]

# Artifact kinds whose meta carries LLM token usage. SLIDES_JSON is
# deliberately EXCLUDED: the ppt stage writes the same token meta onto both
# the slides_json and pptx artifact rows; summing both would double-count
# every token. note_md + pptx is the non-overlapping pair.
_TOKEN_META_KINDS = (ArtifactKind.NOTE_MD, ArtifactKind.PPTX)
_TOKEN_FIELDS = ("prompt_tokens", "completion_tokens", "reasoning_tokens", "total_tokens")


def _require_admin(request: Request) -> None:
    token = settings.admin_token
    if not token:
        raise HTTPException(
            status_code=404,
            detail={"code": "not_found", "message": "Not found."},
        )
    if request.headers.get("X-Admin-Token") != token:
        raise HTTPException(
            status_code=401,
            detail={"code": "unauthorized", "message": "Invalid admin token."},
        )


def _storage_bytes(root: Path) -> int:
    """Total bytes of files under root (best effort: vanished files skip)."""
    if not root.is_dir():
        return 0
    total = 0
    for path in root.rglob("*"):
        try:
            if path.is_file():
                total += path.stat().st_size
        except OSError:
            continue
    return total


@router.get("/stats")
def admin_stats(request: Request, session: DbSession) -> dict:
    _require_admin(request)

    jobs_by_status = {
        status.value: count
        for status, count in session.execute(
            select(Job.status, func.count()).group_by(Job.status)
        ).all()
    }
    artifacts_by_kind = {
        kind.value: count
        for kind, count in session.execute(
            select(Artifact.kind, func.count()).group_by(Artifact.kind)
        ).all()
    }

    tokens = dict.fromkeys(_TOKEN_FIELDS, 0)
    wall_time_s = 0.0
    for meta in session.scalars(
        select(Artifact.meta).where(Artifact.kind.in_(_TOKEN_META_KINDS))
    ):
        if not isinstance(meta, dict):
            continue
        for field in _TOKEN_FIELDS:
            value = meta.get(field)
            if isinstance(value, int):
                tokens[field] += value
        wall = meta.get("wall_time_s")
        if isinstance(wall, (int, float)) and not isinstance(wall, bool):
            wall_time_s += float(wall)

    return {
        "jobs_by_status": jobs_by_status,
        "artifacts_by_kind": artifacts_by_kind,
        "llm_tokens": {
            **tokens,
            "llm_wall_time_s": round(wall_time_s, 1),
        },
        "storage_bytes": _storage_bytes(settings.data_dir / "jobs"),
    }
