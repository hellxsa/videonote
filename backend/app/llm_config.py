"""UI-editable LLM gateway settings (2026-12-31).

Auth: any logged-in user (JWT bearer) — an MVP tradeoff for the
local-network deployment with open registration; the admin-token gate
(costs.py style) is the documented hardening follow-up.

Secret handling: the api_key is never returned in full. GET responds with
a mask (last 4 chars). PUT treats an empty api_key as "keep the stored
key" — the UI shows the mask as a placeholder and only sends a new key
when the user typed one.

Storage: the singleton ``llm_gateway_config`` row (id=1). The worker
resolves it DB-first in build_job_config, env-second — a UI change takes
effect on the next job without any restart.
"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.app.auth import get_current_user
from backend.app.db import get_session
from backend.app.models import LlmGatewayConfig, User

router = APIRouter(prefix="/api/llm-config", tags=["llm-config"])

DbSession = Annotated[Session, Depends(get_session)]
CurrentUser = Annotated[User, Depends(get_current_user)]


class LlmConfigView(BaseModel):
    configured: bool
    base_url: str = ""
    model: str = ""
    api_key_masked: str = ""
    max_context_tokens: int = 131072


class LlmConfigUpdate(BaseModel):
    base_url: str = Field(default="", max_length=512)
    api_key: str = Field(default="", max_length=256, repr=False)
    model: str = Field(default="", max_length=256)
    # Context window in tokens (131072 = 128k). Clamped to a sane range;
    # the notes facade derives the per-chunk input budget from it.
    max_context_tokens: int = Field(default=131072, ge=4096, le=2_000_000)


def _mask(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 4:
        return "*" * len(key)
    return "*" * (len(key) - 4) + key[-4:]


def _view(row: LlmGatewayConfig | None) -> LlmConfigView:
    if row is None:
        return LlmConfigView(configured=False)
    return LlmConfigView(
        configured=bool(row.base_url and row.api_key and row.model),
        base_url=row.base_url,
        model=row.model,
        api_key_masked=_mask(row.api_key),
        max_context_tokens=row.max_context_tokens or 131072,
    )


def _get_row(session: Session) -> LlmGatewayConfig | None:
    return session.scalar(select(LlmGatewayConfig).where(LlmGatewayConfig.id == 1))


@router.get("", response_model=LlmConfigView)
def get_llm_config(user: CurrentUser, session: DbSession) -> LlmConfigView:
    return _view(_get_row(session))


@router.put("", response_model=LlmConfigView)
def put_llm_config(
    body: LlmConfigUpdate, user: CurrentUser, session: DbSession
) -> LlmConfigView:
    row = _get_row(session)
    if row is None:
        row = LlmGatewayConfig(id=1)
        session.add(row)
    row.base_url = body.base_url.strip()
    if body.api_key:  # empty = keep the stored key (UI shows the mask)
        row.api_key = body.api_key
    row.model = body.model.strip()
    row.max_context_tokens = body.max_context_tokens
    session.commit()
    session.refresh(row)
    return _view(row)
