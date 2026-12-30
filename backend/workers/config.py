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

from pathlib import Path
from typing import cast

from backend.app.config import settings
from engine.config import (
    GroqConfig,
    JobConfig,
    LLMConfig,
    TranscriberKind,
    WhisperDevice,
)


def build_job_config(job_dir: Path) -> JobConfig:
    """JobConfig for one job: shared model cache + transcriber + LLM settings."""
    groq = (
        GroqConfig(api_key=settings.groq_api_key)
        if settings.groq_api_key
        else None
    )
    llm = (
        LLMConfig(
            base_url=settings.llm_base_url,
            api_key=settings.llm_api_key,
            model=settings.llm_model,
        )
        if settings.llm_base_url and settings.llm_api_key
        else None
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
