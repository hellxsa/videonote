"""FastAPI application factory.

WP-2 mounts the auth/jobs/sse routers here. The web process stays thin:
no ffmpeg, no ASR, no LLM calls in this process, ever.
"""
from __future__ import annotations

from fastapi import FastAPI

from backend.app import auth, costs, jobs, limits, llm_config, sse


def create_app() -> FastAPI:
    app = FastAPI(title="VideoNote Site", version="0.1.0")

    @app.get("/healthz", tags=["meta"])
    def healthz() -> dict[str, str]:
        return {"status": "ok", "version": app.version}

    # WP-9: in-memory sliding-window rate limiting (per-user /api/*,
    # per-IP /api/auth/*). Single-process only — see limits.py.
    limits.install_rate_limit(app)

    app.include_router(auth.router)
    app.include_router(jobs.router)
    app.include_router(sse.router)
    # WP-9: internal cost-stats surface (JSON only; disabled unless
    # VNS_ADMIN_TOKEN is set — then 404 otherwise).
    app.include_router(costs.router)
    # UI-editable LLM gateway settings (JWT-gated; overrides the env
    # fallback in build_job_config).
    app.include_router(llm_config.router)
    return app


app = create_app()
