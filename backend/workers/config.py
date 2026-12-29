"""Per-job engine configuration construction (WP-3, extended by WP-4).

The worker is the only place that turns app settings into an engine
JobConfig (docs/CONTRACTS.md: engine configuration is passed explicitly per
job; the engine never reads os.environ).

model_dir points at the SHARED whisper cache (data/models): a per-job model
dir would re-download the model for every job — the footgun WP-1 warned
about. WP-4 adds the transcriber settings (VNS_TRANSCRIBER / VNS_WHISPER_MODEL
/ VNS_WHISPER_DEVICE / VNS_GROQ_API_KEY). The Groq key is a secret: it only
ever lands in JobConfig.groq (repr=False) and is never logged.
"""
from __future__ import annotations

from pathlib import Path
from typing import cast

from backend.app.config import settings
from engine.config import (
    GroqConfig,
    JobConfig,
    TranscriberKind,
    WhisperDevice,
)


def build_job_config(job_dir: Path) -> JobConfig:
    """JobConfig for one job: shared model cache + transcriber settings."""
    groq = (
        GroqConfig(api_key=settings.groq_api_key)
        if settings.groq_api_key
        else None
    )
    return JobConfig(
        job_dir=Path(job_dir),
        model_dir=settings.data_dir / "models",
        transcriber=cast(TranscriberKind, settings.transcriber),
        whisper_model=settings.whisper_model,
        whisper_device=cast(WhisperDevice, settings.whisper_device),
        groq=groq,
    )
