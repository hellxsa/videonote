"""SSE progress stream: DB polling, change events, terminal close, ownership."""
from __future__ import annotations

import json
import threading
import time

from backend.app import db as db_mod
from backend.app.models import Job, JobStatus

YOUTUBE = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def _read_events(client, headers, job_id, expected, timeout_s=15):
    """Read SSE lines until ``expected`` status events arrive or timeout."""
    events = []
    deadline = time.monotonic() + timeout_s
    with client.stream("GET", f"/api/jobs/{job_id}/events", headers=headers) as resp:
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        for line in resp.iter_lines():
            if line.startswith("data: "):
                events.append(json.loads(line[len("data: ") :]))
                if len(events) >= expected:
                    break
            if time.monotonic() > deadline:
                break
    return events


def test_sse_streams_status_changes(client, auth_headers, enqueue_mock):
    headers_a, _ = auth_headers
    resp = client.post("/api/jobs/url", json={"url": YOUTUBE}, headers=headers_a)
    job_id = resp.json()["job_id"]

    def mutate():
        # Simulate the worker: claim the job, then let the user cancel it.
        time.sleep(1.2)
        with db_mod.SessionLocal() as s:
            job = s.get(Job, job_id)
            job.set_status(JobStatus.DOWNLOADING, "worker claimed")
            s.commit()
        time.sleep(1.2)
        with db_mod.SessionLocal() as s:
            job = s.get(Job, job_id)
            job.set_status(JobStatus.CANCELLED, "user cancelled")
            s.commit()

    thread = threading.Thread(target=mutate, daemon=True)
    thread.start()
    try:
        events = _read_events(client, headers_a, job_id, expected=3)
    finally:
        thread.join(timeout=10)

    assert [e["status"] for e in events] == ["pending", "downloading", "cancelled"]
    assert events[1]["status_message"] == "worker claimed"
    assert events[2]["status_message"] == "user cancelled"
    assert all(e["updated_at"] for e in events)


def test_sse_closes_on_terminal_state(client, auth_headers, enqueue_mock):
    headers_a, _ = auth_headers
    resp = client.post("/api/jobs/url", json={"url": YOUTUBE}, headers=headers_a)
    job_id = resp.json()["job_id"]

    def fail_it():
        time.sleep(1.2)
        with db_mod.SessionLocal() as s:
            job = s.get(Job, job_id)
            job.set_status(JobStatus.FAILED, "boom")
            s.commit()

    thread = threading.Thread(target=fail_it, daemon=True)
    thread.start()
    try:
        # Stream must END by itself after the failed event (server closes).
        with client.stream("GET", f"/api/jobs/{job_id}/events", headers=headers_a) as resp:
            assert resp.status_code == 200
            statuses = []
            for line in resp.iter_lines():
                if line.startswith("data: "):
                    statuses.append(json.loads(line[len("data: ") :])["status"])
    finally:
        thread.join(timeout=10)
    assert statuses == ["pending", "failed"]


def test_sse_other_user_404(client, auth_headers, enqueue_mock):
    headers_a, headers_b = auth_headers
    resp = client.post("/api/jobs/url", json={"url": YOUTUBE}, headers=headers_a)
    job_id = resp.json()["job_id"]
    assert client.get(f"/api/jobs/{job_id}/events", headers=headers_b).status_code == 404


def test_sse_unknown_job_404(client, auth_headers):
    headers_a, _ = auth_headers
    resp = client.get(f"/api/jobs/{'f' * 32}/events", headers=headers_a)
    assert resp.status_code == 404


def test_sse_requires_token(client):
    assert client.get(f"/api/jobs/{'f' * 32}/events").status_code == 401
