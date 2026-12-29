"""SSE soak: hold N concurrent /events streams for a duration, count drops.

Usage: uv run python scripts/sse_soak.py [base_url] [db_path] [n_streams] [seconds]

Job rows are inserted directly into the DB (the API enqueue path is not
needed for streaming); one user owns them all and each stream watches one
job. A "drop" is a stream that ends before the soak window closes; an
"errors" count covers connect/stream failures. Exit 0 only when every
stream connected and none dropped.
"""
from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import httpx
import sqlalchemy as sa

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.app.models import Job, JobStatus, SourceType  # noqa: E402

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8001").rstrip("/")
DB = sys.argv[2] if len(sys.argv) > 2 else "_smoke.db"
N = int(sys.argv[3]) if len(sys.argv) > 3 else 100
SECONDS = int(sys.argv[4]) if len(sys.argv) > 4 else 600


def insert_jobs(email: str, n: int, run_tag: str) -> list[str]:
    engine = sa.create_engine(f"sqlite:///{DB}")
    # Unique per run so repeated soaks against the same DB never collide.
    job_ids = [f"{run_tag:016x}{i:016x}" for i in range(n)]
    with engine.begin() as conn:
        user_id = conn.execute(
            sa.text("SELECT id FROM users WHERE email = :e"), {"e": email}
        ).scalar_one()
        conn.execute(
            sa.insert(Job),
            [
                {
                    "id": job_id,
                    "user_id": user_id,
                    "source_type": SourceType.URL,
                    "source_ref": f"https://example.com/soak/{run_tag}/{job_id}",
                    "platform": "generic",
                    "status": JobStatus.PENDING,
                    "status_message": "",
                }
                for job_id in job_ids
            ],
        )
    engine.dispose()
    return job_ids


async def main() -> None:
    email = f"soak-{time.time_ns()}@example.com"
    password = "soak-password-123"
    async with httpx.AsyncClient(
        base_url=BASE,
        timeout=httpx.Timeout(10, read=None),
        limits=httpx.Limits(max_connections=N + 50, max_keepalive_connections=N + 50),
    ) as client:
        r = await client.post("/api/auth/register", json={"email": email, "password": password})
        r.raise_for_status()
        r = await client.post("/api/auth/login", json={"email": email, "password": password})
        r.raise_for_status()
        token = r.json()["access_token"]
        headers = {"Authorization": f"Bearer {token}", "Accept": "text/event-stream"}

        run_tag = time.time_ns() & ((1 << 64) - 1)
        job_ids = insert_jobs(email, N, run_tag)
        print(f"registered {email}; inserted {N} job rows into {DB}", flush=True)

        stats = {"connected": 0, "events": 0, "errors": 0, "drops": 0}
        stop = asyncio.Event()

        async def watch(index: int, job_id: str) -> None:
            early_end = False
            try:
                async with client.stream(
                    "GET", f"/api/jobs/{job_id}/events", headers=headers
                ) as resp:
                    if resp.status_code != 200:
                        stats["errors"] += 1
                        print(f"stream {index}: HTTP {resp.status_code}", flush=True)
                        return
                    stats["connected"] += 1
                    async for line in resp.aiter_lines():
                        if stop.is_set():
                            break
                        if line.startswith("data: "):
                            stats["events"] += 1
                    if not stop.is_set():
                        early_end = True  # server closed the stream early
            except Exception as exc:  # noqa: BLE001 - soak counts any failure
                stats["errors"] += 1
                print(f"stream {index}: {type(exc).__name__}: {exc}", flush=True)
                return
            if early_end:
                stats["drops"] += 1
                print(f"stream {index}: DROPPED before end of window", flush=True)

        started = time.monotonic()
        tasks = [asyncio.create_task(watch(i, jid)) for i, jid in enumerate(job_ids)]
        # Grace period so streams can observe `stop` between keep-alives.
        await asyncio.sleep(SECONDS)
        stop.set()
        done, pending = await asyncio.wait(
            [asyncio.ensure_future(t) for t in tasks], timeout=60
        )
        elapsed = time.monotonic() - started
        for t in pending:
            t.cancel()
            stats["drops"] += 1
            print("stream: cancelled at deadline (counted as drop)", flush=True)

        print(
            f"soak result: connected={stats['connected']}/{N} "
            f"events={stats['events']} errors={stats['errors']} drops={stats['drops']} "
            f"elapsed={elapsed:.0f}s",
            flush=True,
        )
        ok = (
            stats["connected"] == N
            and stats["errors"] == 0
            and stats["drops"] == 0
        )
        print("SOAK PASS" if ok else "SOAK FAIL", flush=True)
        sys.exit(0 if ok else 1)


if __name__ == "__main__":
    asyncio.run(main())
