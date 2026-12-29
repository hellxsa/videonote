"""FastAPI application factory.

WP-2 mounts the auth/jobs/sse routers here. The web process stays thin:
no ffmpeg, no ASR, no LLM calls in this process, ever.
"""
from __future__ import annotations

from fastapi import FastAPI


def create_app() -> FastAPI:
    app = FastAPI(title="VideoNote Site", version="0.1.0")

    @app.get("/healthz", tags=["meta"])
    def healthz() -> dict[str, str]:
        return {"status": "ok", "version": app.version}

    # WP-2: app.include_router(auth.router), jobs.router, sse.router
    return app


app = create_app()
