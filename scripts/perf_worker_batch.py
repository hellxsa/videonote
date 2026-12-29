"""WP-3 perf baseline: drain N URL jobs through the worker pool, report wall time.

Usage: uv run python scripts/perf_worker_batch.py [base_url] [n] [video_url]

Registers a fresh user, creates N URL jobs, then polls until every job has
left PENDING (in WP-3 a downloaded job parks at DOWNLOADING; terminal
statuses also count as drained). Reports total wall time and the final
status of each job. Peak worker memory is sampled separately with
`docker stats --no-stream` while this runs.

Scaling note: this measures ONE worker container (the compose default).
Throughput scales by running more worker containers against the same queue.
"""
from __future__ import annotations

import sys
import time
from collections import Counter

import httpx

DEFAULT_VIDEO = "https://www.youtube.com/watch?v=jNQXAC9IVRw"  # 19s public video
POLL_INTERVAL_S = 2
TIMEOUT_S = 3600


def main() -> None:
    base = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
    n = int(sys.argv[2]) if len(sys.argv) > 2 else 10
    video = sys.argv[3] if len(sys.argv) > 3 else DEFAULT_VIDEO

    with httpx.Client(base_url=base, timeout=30) as client:
        email = f"perf-batch-{time.time_ns()}@example.com"
        password = "perf-batch-password-123"
        r = client.post("/api/auth/register", json={"email": email, "password": password})
        r.raise_for_status()
        r = client.post("/api/auth/login", json={"email": email, "password": password})
        r.raise_for_status()
        headers = {"Authorization": f"Bearer {r.json()['access_token']}"}

        t0 = time.perf_counter()
        job_ids: list[str] = []
        for i in range(n):
            r = client.post("/api/jobs/url", json={"url": video}, headers=headers)
            assert r.status_code == 201, f"job {i}: {r.status_code} {r.text}"
            job_ids.append(r.json()["job_id"])
        created_s = time.perf_counter() - t0

        pending = set(job_ids)
        final: dict[str, str] = {}
        deadline = time.perf_counter() + TIMEOUT_S
        while pending and time.perf_counter() < deadline:
            for jid in sorted(pending):
                r = client.get(f"/api/jobs/{jid}", headers=headers)
                r.raise_for_status()
                status = r.json()["status"]
                if status != "pending":
                    final[jid] = status
                    pending.discard(jid)
            if pending:
                time.sleep(POLL_INTERVAL_S)
        wall_s = time.perf_counter() - t0

    missing = sorted(set(job_ids) - set(final))
    counts = Counter(final.values())
    print(f"n={n} video={video}")
    print(f"enqueue_wall_s={created_s:.2f}")
    print(f"total_wall_s={wall_s:.1f} (all {n} jobs left PENDING)")
    print(f"final_status_counts={dict(counts)}")
    if missing:
        print(f"NOT_DRAINED_WITHIN_TIMEOUT={len(missing)} e.g. {missing[:3]}")
    ok = not missing and counts.get("failed", 0) == 0 and counts.get("cancelled", 0) == 0
    print(f"bar all jobs drained without failure: {'PASS' if ok else 'FAIL'}")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
