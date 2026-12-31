"""Rate-limiting middleware (WP-9): sliding-window behavior and keys.

The limiter store is per-process (documented single-process caveat in
limits.py). Tests drive it through the real middleware with lowered
limits (settings are read per request, so monkeypatch works), and verify
the window SLIDES by rewinding recorded hit timestamps instead of
sleeping real minutes.
"""
from __future__ import annotations

import time

from backend.app.config import settings
from backend.app.main import app


def _limiter():
    return app.state.rate_limiter


def test_burst_under_limit_passes(client, auth_headers, enqueue_mock, data_dir, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_api_per_min", 5)
    headers_a, _ = auth_headers
    for i in range(5):
        resp = client.get("/api/jobs", headers=headers_a)
        assert resp.status_code == 200, f"request {i} unexpectedly limited"


def test_over_limit_429_with_retry_after(client, auth_headers, enqueue_mock, data_dir, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_api_per_min", 3)
    headers_a, _ = auth_headers
    for _ in range(3):
        assert client.get("/api/jobs", headers=headers_a).status_code == 200

    resp = client.get("/api/jobs", headers=headers_a)
    assert resp.status_code == 429
    assert resp.json()["detail"]["code"] == "rate_limited"
    retry_after = resp.headers.get("Retry-After")
    assert retry_after is not None and int(retry_after) >= 1


def test_window_slides(client, auth_headers, enqueue_mock, data_dir, monkeypatch):
    """After the oldest hits leave the window, requests pass again."""
    monkeypatch.setattr(settings, "rate_limit_api_per_min", 2)
    headers_a, _ = auth_headers
    assert client.get("/api/jobs", headers=headers_a).status_code == 200
    assert client.get("/api/jobs", headers=headers_a).status_code == 200
    assert client.get("/api/jobs", headers=headers_a).status_code == 429

    # Rewind every recorded hit to before the window: the next request
    # must purge them and be allowed. (Sliding, not a fixed-minute bucket.)
    limiter = _limiter()
    stale = time.monotonic() - 61.0
    for deque_ in limiter._hits.values():
        deque_.clear()
        deque_.extend([stale, stale])

    assert client.get("/api/jobs", headers=headers_a).status_code == 200


def test_auth_per_ip_limit_counts_failed_attempts(client, monkeypatch):
    """Login brute-force guard: per-IP on /api/auth/*, failures count too."""
    monkeypatch.setattr(settings, "rate_limit_auth_per_min", 2)
    _limiter().reset()
    body = {"email": "nobody@example.com", "password": "wrong-password"}
    assert client.post("/api/auth/login", json=body).status_code == 401
    assert client.post("/api/auth/login", json=body).status_code == 401

    resp = client.post("/api/auth/login", json=body)
    assert resp.status_code == 429
    assert resp.json()["detail"]["code"] == "rate_limited"
    assert resp.headers.get("Retry-After") is not None


def test_non_api_paths_are_not_limited(client, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_api_per_min", 1)
    _limiter().reset()
    for _ in range(5):
        assert client.get("/healthz").status_code == 200


def test_distinct_users_have_distinct_windows(
    client, auth_headers, enqueue_mock, data_dir, monkeypatch
):
    monkeypatch.setattr(settings, "rate_limit_api_per_min", 1)
    headers_a, headers_b = auth_headers
    assert client.get("/api/jobs", headers=headers_a).status_code == 200
    assert client.get("/api/jobs", headers=headers_a).status_code == 429
    # User B's window is untouched: per-user keys, not per-IP.
    assert client.get("/api/jobs", headers=headers_b).status_code == 200


def test_default_limits_match_plan():
    assert settings.rate_limit_api_per_min == 120
    assert settings.rate_limit_auth_per_min == 10
