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
    # Gateway context window in tokens. The notes facade derives the
    # per-chunk input budget from it (engine.llm_base.chunk_budget).
    # 131072 = 128k — the deployment's gateway (2026-12-31); editable per
    # gateway from the UI (/settings -> llm_gateway_config.max_context_tokens).
    max_context_tokens: int = 131072
    # Vision input (2027-01-01): notes/slides send keyframes as image blocks
    # when True (the operator gateway is multimodal — verified live). The
    # choke point degrades to text-only once per job if the gateway rejects
    # image input, so a wrong True on a vision-less gateway costs one failed
    # call, never a failed job. VNS_LLM_VISION=0 disables proactively.
    vision: bool = True


@dataclass(frozen=True)
class GroqConfig:
    """Groq speech-to-text endpoint (OpenAI-compatible audio.transcriptions).

    Only needed when JobConfig.transcriber == "groq". The Groq API is
    OpenAI-compatible, so base_url defaults to the public Groq endpoint.
    """

    api_key: str = field(repr=False)
    base_url: str = "https://api.groq.com/openai/v1"
    model: str = "whisper-large-v3"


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
    # WP-1 additions (engine facades need them; all optional with safe defaults):
    # - proxy_url: explicit per-job proxy for outbound fetches (YouTube/Bilibili
    #   downloads, Groq/LLM clients). Upstream read a global proxy config file +
    #   HTTP_PROXY env; the site passes it explicitly. None = no proxy.
    # - model_dir: shared whisper model cache root. None falls back to
    #   job_dir/models (correct but re-downloads per job; workers should set a
    #   shared path, e.g. data/models).
    # - groq: credentials/model for the "groq" transcriber engine.
    proxy_url: str | None = None
    model_dir: Path | None = None
    groq: GroqConfig | None = None

    @property
    def raw_dir(self) -> Path:
        return self.job_dir / "raw"

    @property
    def gen_dir(self) -> Path:
        return self.job_dir / "gen"

    @property
    def whisper_model_dir(self) -> Path:
        """Whisper model cache directory (HF download_root)."""
        return (self.model_dir or (self.job_dir / "models")) / "whisper"
