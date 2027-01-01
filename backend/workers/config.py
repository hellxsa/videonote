"""Per-job engine configuration construction (WP-3, extended by WP-4/WP-6).

The worker is the only place that turns app settings into an engine
JobConfig (docs/CONTRACTS.md: engine configuration is passed explicitly per
job; the engine never reads os.environ).

model_dir points at the SHARED whisper cache (data/models): a per-job model
dir would re-download the model for every job — the footgun WP-1 warned
about. WP-4 adds the transcriber settings (VNS_TRANSCRIBER / VNS_WHISPER_MODEL
/ VNS_WHISPER_DEVICE / VNS_GROQ_API_KEY). The Groq key is a secret: it only
ever lands in JobConfig.groq (repr=False) and is never logged.
WP-6 adds the LLM gateway settings (VNS_LLM_BASE_URL / VNS_LLM_API_KEY /
VNS_LLM_MODEL): JobConfig.llm is set when base_url AND api_key are both
present, else None (the note stage then fails with llm_not_configured). The
LLM key is a secret: JobConfig.llm.api_key carries repr=False, never logged.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import cast

from backend.app import db as db_mod
from backend.app.config import settings
from backend.app.models import LlmGatewayConfig
from engine.config import (
    GroqConfig,
    JobConfig,
    LLMConfig,
    TranscriberKind,
    WhisperDevice,
)

logger = logging.getLogger(__name__)


def _db_llm_config() -> LLMConfig | None:
    """The UI-configured gateway (singleton row), when complete.

    2026-12-31: settings edited from the UI override the env fallback.
    Resolution happens per job (build_job_config runs per task), so a UI
    change takes effect on the next job without any restart. Any DB
    problem falls back to env — config reading must never break job runs.
    """
    try:
        with db_mod.SessionLocal() as s:
            row = s.get(LlmGatewayConfig, 1)
        if row is None or not (row.base_url and row.api_key and row.model):
            return None
        return LLMConfig(
            base_url=row.base_url,
            api_key=row.api_key,
            model=row.model,
            max_context_tokens=row.max_context_tokens or 131072,
            vision=settings.llm_vision,
        )
    except Exception:
        logger.warning(
            "llm gateway: DB config unreadable; falling back to env",
            exc_info=True,
        )
        return None


def build_job_config(job_dir: Path) -> JobConfig:
    """JobConfig for one job: shared model cache + transcriber + LLM settings."""
    groq = (
        GroqConfig(api_key=settings.groq_api_key)
        if settings.groq_api_key
        else None
    )
    # LLM gateway: UI-configured (DB) first, env fallback second.
    llm = _db_llm_config()
    if llm is None and settings.llm_base_url and settings.llm_api_key:
        llm = LLMConfig(
            base_url=settings.llm_base_url,
            api_key=settings.llm_api_key,
            model=settings.llm_model,
            vision=settings.llm_vision,
        )
    return JobConfig(
        job_dir=Path(job_dir),
        model_dir=settings.data_dir / "models",
        transcriber=cast(TranscriberKind, settings.transcriber),
        whisper_model=settings.whisper_model,
        whisper_device=cast(WhisperDevice, settings.whisper_device),
        groq=groq,
        llm=llm,
    )
