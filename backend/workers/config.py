"""Per-job engine configuration construction (WP-3).

The worker is the only place that turns app settings into an engine
JobConfig (docs/CONTRACTS.md: engine configuration is passed explicitly per
job; the engine never reads os.environ).

model_dir points at the SHARED whisper cache (data/models): a per-job model
dir would re-download the model for every job — the footgun WP-1 warned
about. Later stages extend build_job_config here as their needs land.
"""
from __future__ import annotations

from pathlib import Path

from backend.app.config import settings
from engine.config import JobConfig


def build_job_config(job_dir: Path) -> JobConfig:
    """JobConfig for one job. WP-3 needs nothing beyond the shared cache."""
    return JobConfig(
        job_dir=Path(job_dir),
        model_dir=settings.data_dir / "models",
    )
