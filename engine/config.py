"""Per-job engine configuration.

One frozen dataclass travels with every job. The engine never reads
os.environ and never keeps module-level mutable state (docs/CONTRACTS.md).
Secrets carry repr=False so they cannot leak through logs or error messages.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

TranscriberKind = Literal["faster-whisper", "groq"]
WhisperDevice = Literal["auto", "cpu", "cuda", "mps"]


@dataclass(frozen=True)
class LLMConfig:
    """OpenAI-compatible endpoint used by the notes and slides stages."""

    base_url: str
    api_key: str = field(repr=False)
    model: str


@dataclass(frozen=True)
class JobConfig:
    """Everything the pipeline needs for one job.

    job_dir is the per-job data directory (data/jobs/<job_id>/).
    raw/ under it holds source media, gen/ holds generated artifacts.
    """

    job_dir: Path
    transcriber: TranscriberKind = "faster-whisper"
    whisper_model: str = "small"
    whisper_device: WhisperDevice = "auto"
    language: str | None = None
    max_frames: int = 30
    frame_interval_s: int = 6
    llm: LLMConfig | None = None

    @property
    def raw_dir(self) -> Path:
        return self.job_dir / "raw"

    @property
    def gen_dir(self) -> Path:
        return self.job_dir / "gen"
