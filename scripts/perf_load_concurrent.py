"""WP-9 load check: N concurrent job creations across M users, API p95.

Usage: uv run python scripts/perf_load_concurrent.py [base_url] [users] [jobs_per_user]
Defaults: http://127.0.0.1:8000 5 users x 2 jobs (cap-compliant: the
concurrent-job cap is 2 per user, so every creation should land 201).

Registration/login happens BEFORE the measured phase (unmeasured warm-up,
same rationale as perf_url_job.py). The measured phase fires all
users*jobs_per_user POST /api/jobs/url requests concurrently and reports
p95 (nearest-rank + interpolated), the status histogram, and the ratio
against the WP-2 baseline (4.9 ms POST /api/jobs/url). Bar: degradation
beyond 2x baseline = fail; no 5xx storms.

The worker drains what it can afterwards — pipeline success is NOT the
point here (the LLM gateway may be down); API stability and queue
behavior are.
"""
from __future__ import annotations

import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import httpx

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
USERS = int(sys.argv[2]) if len(sys.argv) > 2 else 5
JOBS_PER_USER = int(sys.argv[3]) if len(sys.argv) > 3 else 2

WP2_BASELINE_MS = 4.9  # WP-2 perf baseline: POST /api/jobs/url p95


def main() -> None:
    stamp = time.time_ns()
    # trust_env=False: this script measures a LOCAL backend. httpx>=0.28
    # picks up the OS system proxy when trust_env is on, which would both
    # break connectivity when no proxy is listening and skew the latency
    # numbers through one when it is. Direct connection is the only honest
    # measurement path here.
    with httpx.Client(base_url=BASE, timeout=30, trust_env=False) as client:
        # --- Unmeasured: register + login one throwaway user per slot -----
        headers_list: list[dict] = []
        for u in range(USERS):
            email = f"load-{stamp}-{u}@example.com"
            password = "load-password-123"
            r = client.post("/api/auth/register", json={"email": email, "password": password})
            r.raise_for_status()
            r = client.post("/api/auth/login", json={"email": email, "password": password})
            r.raise_for_status()
            headers_list.append({"Authorization": f"Bearer {r.json()['access_token']}"})

        # Warm-up: one unmeasured request so lazy init does not skew the batch.
        # It must NOT count toward the measured phase: cancel it right away
        # (or let the worker fail it) so user 0 starts from zero active jobs
        # like everyone else — otherwise its second measured creation hits
        # the concurrent-job cap and the histogram is polluted with a 429.
        r = client.post(
            "/api/jobs/url",
            json={"url": f"https://www.youtube.com/watch?v=load-warmup-{stamp}"},
            headers=headers_list[0],
        )
        assert r.status_code == 201, r.text
        warmup_job = r.json()["job_id"]
        # 409 here just means the worker already moved it to a terminal
        # status — either way it no longer counts toward the cap.
        client.post(f"/api/jobs/{warmup_job}/cancel", headers=headers_list[0])

        # --- Measured: all creations concurrently --------------------------
        requests = [
            (u, i) for u in range(USERS) for i in range(JOBS_PER_USER)
        ]

        def fire(slot: tuple[int, int]) -> tuple[int, float, int]:
            u, i = slot
            # source_ref has no uniqueness constraint; the URL only needs to
            # be a valid whitelisted link the queue will accept.
            url = f"https://www.youtube.com/watch?v=load-{stamp}-{u}-{i}"
            t0 = time.perf_counter()
            r = client.post("/api/jobs/url", json={"url": url}, headers=headers_list[u])
            dt_ms = (time.perf_counter() - t0) * 1000
            return r.status_code, dt_ms, r.status_code

        with ThreadPoolExecutor(max_workers=len(requests)) as pool:
            results = list(pool.map(fire, requests))

    latencies = sorted(dt for _, dt, _ in results)
    statuses: dict[int, int] = {}
    for code, _, _ in results:
        statuses[code] = statuses.get(code, 0) + 1

    p95_nearest = latencies[-1]
    idx = 0.95 * (len(latencies) - 1)
    lo, hi = int(idx), min(int(idx) + 1, len(latencies) - 1)
    p95_interp = latencies[lo] + (latencies[hi] - latencies[lo]) * (idx - lo)

    n = len(latencies)
    print(f"users={USERS} jobs_per_user={JOBS_PER_USER} n={n}")
    print(f"statuses={statuses}")
    print(
        f"min={latencies[0]:.1f}ms median={statistics.median(latencies):.1f}ms "
        f"max={latencies[-1]:.1f}ms"
    )
    print(f"p95(nearest-rank)={p95_nearest:.1f}ms p95(interpolated)={p95_interp:.1f}ms")
    print(f"wp2_baseline={WP2_BASELINE_MS}ms ratio_nearest={p95_nearest / WP2_BASELINE_MS:.2f}x")
    server_errors = sum(c for code, c in statuses.items() if code >= 500)
    print(f"5xx_count={server_errors}")
    print("all_ms=" + ",".join(f"{v:.1f}" for v in latencies))


if __name__ == "__main__":
    main()
