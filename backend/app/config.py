"""Application settings. Environment prefix VNS_, optional .env file.

Reading env at import is fine here (web layer). The engine package forbids it.
"""
from __future__ import annotations

from pathlib import Path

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

    # MVP platform whitelist (plan section 1). Anything else gets a clear 422.
    # Douyin/Xiaohongshu/Kuaishou need login state and are out of scope for a
    # public site.
    supported_url_platforms: tuple[str, ...] = ("youtube", "bilibili", "generic")


settings = Settings()
