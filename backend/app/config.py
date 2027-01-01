"""Application settings. Environment prefix VNS_, optional .env file.

Reading env at import is fine here (web layer). The engine package forbids it.
"""
from __future__ import annotations

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="VNS_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://videonote:videonote@localhost:5432/videonote"
    redis_url: str = "redis://localhost:6379/0"
    data_dir: Path = Path("data")

    jwt_secret: str = "dev-only-change-me"
    jwt_algorithm: str = "HS256"
    access_token_ttl_minutes: int = 60 * 24

    max_upload_bytes: int = 2 * 1024 * 1024 * 1024
    max_concurrent_jobs_per_user: int = 2

    # Rate limiting (backend/app/limits.py): in-memory sliding window,
    # per-process only. A multi-worker deployment needs Redis-backed
    # limiting — out of MVP scope (documented in limits.py).
    rate_limit_api_per_min: int = 120
    rate_limit_auth_per_min: int = 10

    # Daily artifact TTL: the sweeper's hourly maintenance gate deletes jobs
    # (DB rows + data/jobs/<id> dirs) whose created_at is older than this.
    # 0 disables cleanup entirely. data/models and data/config are NEVER
    # touched (VideoNote-MCP cleanup semantics: the shared model cache and
    # config survive; only per-job artifacts expire).
    artifact_ttl_days: int = 30

    # Internal admin surface (GET /api/admin/stats, backend/app/costs.py).
    # Empty -> the endpoint 404s (disabled). Set VNS_ADMIN_TOKEN to enable;
    # the secret is never logged and never returned in a response body.
    admin_token: str = Field(default="", repr=False)

    # MVP platform whitelist (plan section 1). Anything else gets a clear 422.
    # Douyin/Xiaohongshu/Kuaishou need login state and are out of scope for a
    # public site.
    supported_url_platforms: tuple[str, ...] = ("youtube", "bilibili", "generic")

    # Transcription (WP-4). Values flow into engine JobConfig via
    # backend.workers.config.build_job_config; the engine validates the
    # transcriber/device values at stage run (EngineConfigError -> FAILED with
    # error_code engine_config), so invalid settings surface as a clear job
    # failure rather than a boot crash.
    transcriber: str = "faster-whisper"  # "faster-whisper" | "groq"
    whisper_model: str = "small"
    whisper_device: str = "auto"  # "auto" | "cpu" | "cuda" | "mps"
    # Secret: repr=False keeps it out of repr()/tracebacks; never log it.
    groq_api_key: str = Field(default="", repr=False)

    # LLM gateway for the notes stage (WP-6): OpenAI-compatible endpoint.
    # Values flow into engine JobConfig.llm via build_job_config; base_url and
    # api_key both empty -> JobConfig.llm is None and the note stage fails
    # with the stable code llm_not_configured (not a crash).
    llm_base_url: str = ""
    # Secret: repr=False keeps it out of repr()/tracebacks; never log it,
    # never return it in an API response (docs/CONTRACTS.md engine rule 4).
    llm_api_key: str = Field(default="", repr=False)
    llm_model: str = ""
    # Vision input for the notes/slides stages (2027-01-01): keyframes go to
    # the gateway as image blocks. The choke point degrades to text-only
    # automatically when the gateway rejects image input; set 0 to disable
    # proactively on a vision-less gateway.
    llm_vision: bool = True


settings = Settings()
