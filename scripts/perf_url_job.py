"""Measure POST /api/jobs/url latency: 10 sequential requests, report p95.

Usage: uv run python scripts/perf_url_job.py [base_url]
One warm-up request is made first (unmeasured) so lazy init does not skew
the measured batch.
"""
from __future__ import annotations

import statistics
import sys
import time

import httpx

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8001").rstrip("/")
N = 10


def main() -> None:
    with httpx.Client(base_url=BASE, timeout=10) as client:
        email = f"perf-{time.time_ns()}@example.com"
        password = "perf-password-123"
        r = client.post("/api/auth/register", json={"email": email, "password": password})
        r.raise_for_status()
        r = client.post("/api/auth/login", json={"email": email, "password": password})
        r.raise_for_status()
        token = r.json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}

        # Warm-up (unmeasured): first request pays lazy-import/connection cost.
        r = client.post(
            "/api/jobs/url",
            json={"url": "https://www.youtube.com/watch?v=perf-warmup"},
            headers=headers,
        )
        assert r.status_code == 201, r.text

        latencies = []
        for i in range(N):
            t0 = time.perf_counter()
            r = client.post(
                "/api/jobs/url",
                json={"url": f"https://www.youtube.com/watch?v=perf-{i}"},
                headers=headers,
            )
            dt_ms = (time.perf_counter() - t0) * 1000
            assert r.status_code == 201, f"request {i}: {r.status_code} {r.text}"
            latencies.append(dt_ms)

    latencies.sort()
    # Nearest-rank p95 over 10 samples is the max; also report the
    # interpolated (numpy-default) value for reference.
    p95_nearest = latencies[-1]
    idx = 0.95 * (len(latencies) - 1)
    lo, hi = int(idx), min(int(idx) + 1, len(latencies) - 1)
    p95_interp = latencies[lo] + (latencies[hi] - latencies[lo]) * (idx - lo)
    print(f"n={N} min={latencies[0]:.1f}ms median={statistics.median(latencies):.1f}ms "
          f"max={latencies[-1]:.1f}ms")
    print(f"p95(nearest-rank)={p95_nearest:.1f}ms p95(interpolated)={p95_interp:.1f}ms")
    print("all_ms=" + ",".join(f"{v:.1f}" for v in latencies))
    ok = p95_nearest < 300
    print(f"bar p95<300ms: {'PASS' if ok else 'FAIL'}")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
