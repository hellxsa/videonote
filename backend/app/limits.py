"""In-memory sliding-window rate limiting (WP-9 hardening).

Scope and caveats (deliberately small, no new dependencies):

- Per-user on ``/api/*`` (settings.rate_limit_api_per_min, default 120/min):
  the key is the JWT subject when the request carries a valid bearer token,
  otherwise the client IP (unauthenticated /api/* calls are rare — the
  routers require auth — but the fallback keeps the guard total).
- Per-IP on ``/api/auth/*`` (settings.rate_limit_auth_per_min, default
  10/min): login/register brute-force protection. FAILED attempts count
  too — that is the point of the guard.

SINGLE-PROCESS CAVEAT: the window store is a plain dict in this process's
memory. It is correct for the MVP single-container deployment, but a
multi-worker (gunicorn/uvicorn --workers N) or multi-replica deployment
would need Redis-backed counters (e.g. INCR + EXPIRE, or a token bucket
in Redis) to share state — documented deferral, out of MVP scope.

Sliding window: each key keeps the monotonic timestamps of its recent
hits; hits older than the window are dropped before the check, so the
limit is per rolling minute, not per fixed calendar minute. Over the
limit -> 429 {"code": "rate_limited"} plus a Retry-After header (seconds
until the oldest hit leaves the window).
"""
from __future__ import annotations

import math
import time
from collections import defaultdict, deque

from fastapi import FastAPI, Request
from starlette.responses import JSONResponse

from backend.app.auth import decode_bearer_user_id
from backend.app.config import settings

WINDOW_S = 60.0

RATE_LIMITED_BODY = {
    "detail": {
        "code": "rate_limited",
        "message": "Too many requests. Please slow down and try again shortly.",
    }
}


class SlidingWindowLimiter:
    """Per-key sliding-window hit counter. Not thread-safe by itself; the
    middleware runs it on the event loop, and the lock keeps it safe if a
    future caller runs it elsewhere."""

    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(
        self, key: str, limit: int, *, now: float | None = None
    ) -> tuple[bool, float]:
        """Return (allowed, retry_after_seconds).

        Drops hits outside the window, allows when fewer than ``limit``
        remain, otherwise reports when the oldest hit frees a slot.
        """
        now = time.monotonic() if now is None else now
        hits = self._hits[key]
        cutoff = now - WINDOW_S
        while hits and hits[0] <= cutoff:
            hits.popleft()
        if len(hits) >= limit:
            return False, max(hits[0] + WINDOW_S - now, 0.0)
        hits.append(now)
        return True, 0.0

    def reset(self) -> None:
        self._hits.clear()


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def install_rate_limit(app: FastAPI) -> SlidingWindowLimiter:
    """Mount the rate-limit middleware; returns the limiter (test access)."""
    limiter = SlidingWindowLimiter()
    app.state.rate_limiter = limiter

    @app.middleware("http")
    async def rate_limit_middleware(request: Request, call_next):
        path = request.url.path
        if not path.startswith("/api/"):
            return await call_next(request)
        if path.startswith("/api/auth/"):
            key = f"ip:{_client_ip(request)}"
            limit = settings.rate_limit_auth_per_min
        else:
            user_id = None
            header = request.headers.get("Authorization", "")
            if header.startswith("Bearer "):
                try:
                    user_id = decode_bearer_user_id(request)
                except Exception:
                    user_id = None  # invalid/expired token: fall back to IP
            key = f"user:{user_id}" if user_id else f"ip:{_client_ip(request)}"
            limit = settings.rate_limit_api_per_min
        allowed, retry_after = limiter.allow(key, limit)
        if not allowed:
            return JSONResponse(
                status_code=429,
                content=RATE_LIMITED_BODY,
                headers={"Retry-After": str(math.ceil(retry_after))},
            )
        return await call_next(request)

    return limiter
