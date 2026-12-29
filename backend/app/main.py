"""FastAPI application factory.

WP-2 mounts the auth/jobs/sse routers here. The web process stays thin:
no ffmpeg, no ASR, no LLM calls in this process, ever.
"""
from __future__ import annotations

from fastapi import FastAPI

from backend.app import auth, jobs, sse


def create_app() -> FastAPI:
    app = FastAPI(title="VideoNote Site", version="0.1.0")

    @app.get("/healthz", tags=["meta"])
    def healthz() -> dict[str, str]:
        return {"status": "ok", "version": app.version}

    app.include_router(auth.router)
    app.include_router(jobs.router)
    app.include_router(sse.router)
    return app


app = create_app()
