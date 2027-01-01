"""Job list/detail/cancel/retry, ownership isolation, pagination."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from backend.app.models import Job, JobStatus, SourceType, User

YOUTUBE = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def _make_url_job(client, headers, url=YOUTUBE):
    resp = client.post("/api/jobs/url", json={"url": url}, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()["job_id"]


def _set_status(session, job_id, status, message=""):
    job = session.get(Job, job_id)
    job.set_status(status, message)
    session.commit()
    return job


def _user_by_email(session, email):
    return session.query(User).filter(User.email == email).one()


# --- list / detail ---------------------------------------------------------


def test_list_jobs_requires_token(client):
    assert client.get("/api/jobs").status_code == 401


def test_list_jobs_newest_first_with_limit_offset(client, auth_headers, session):
    headers_a, _ = auth_headers
    user = _user_by_email(session, "alice@example.com")
    now = datetime(2026, 1, 1, tzinfo=UTC)
    for i, age_h in enumerate((3, 2, 1, 0)):
        session.add(
            Job(
                user_id=user.id,
                source_type=SourceType.URL,
                source_ref=f"https://example.com/v{i}",
                platform="generic",
                created_at=now - timedelta(hours=age_h),
                updated_at=now - timedelta(hours=age_h),
            )
        )
    session.commit()

    resp = client.get("/api/jobs", headers=headers_a)
    assert resp.status_code == 200
    refs = [item["source_ref"] for item in resp.json()["items"]]
    assert refs == [
        "https://example.com/v3",
        "https://example.com/v2",
        "https://example.com/v1",
        "https://example.com/v0",
    ]

    page = client.get("/api/jobs?limit=2&offset=1", headers=headers_a).json()
    assert [item["source_ref"] for item in page["items"]] == [
        "https://example.com/v2",
        "https://example.com/v1",
    ]


def test_list_jobs_only_own_jobs(client, auth_headers):
    headers_a, headers_b = auth_headers
    _make_url_job(client, headers_a)
    assert client.get("/api/jobs", headers=headers_b).json()["items"] == []


def test_detail_ok_and_unknown_404(client, auth_headers):
    headers_a, _ = auth_headers
    job_id = _make_url_job(client, headers_a)
    resp = client.get(f"/api/jobs/{job_id}", headers=headers_a)
    assert resp.status_code == 200
    assert resp.json()["id"] == job_id
    assert resp.json()["status"] == "pending"

    missing = client.get(f"/api/jobs/{'f' * 32}", headers=headers_a)
    assert missing.status_code == 404


def test_other_user_gets_404_on_detail_cancel_retry(client, auth_headers):
    headers_a, headers_b = auth_headers
    job_id = _make_url_job(client, headers_a)
    assert client.get(f"/api/jobs/{job_id}", headers=headers_b).status_code == 404
    assert client.post(f"/api/jobs/{job_id}/cancel", headers=headers_b).status_code == 404
    assert client.post(f"/api/jobs/{job_id}/retry", headers=headers_b).status_code == 404


# --- cancel ----------------------------------------------------------------


def test_cancel_from_pending_ok(client, auth_headers, session):
    headers_a, _ = auth_headers
    job_id = _make_url_job(client, headers_a)
    resp = client.post(f"/api/jobs/{job_id}/cancel", headers=headers_a)
    assert resp.status_code == 200
    assert resp.json()["status"] == "cancelled"
    assert session.get(Job, job_id).status is JobStatus.CANCELLED


@pytest.mark.parametrize(
    "status",
    [
        JobStatus.DOWNLOADING,
        JobStatus.TRANSCRIBING,
        JobStatus.ANALYZING_FRAMES,
        JobStatus.GENERATING_NOTE,
        JobStatus.GENERATING_PPT,
    ],
)
def test_cancel_legal_from_every_active_state(client, auth_headers, session, status):
    headers_a, _ = auth_headers
    job_id = _make_url_job(client, headers_a)
    _advance_to(session, job_id, status)
    resp = client.post(f"/api/jobs/{job_id}/cancel", headers=headers_a)
    assert resp.status_code == 200
    assert session.get(Job, job_id).status is JobStatus.CANCELLED


def _advance_to(session, job_id, target):
    path = {
        JobStatus.DOWNLOADING: [JobStatus.DOWNLOADING],
        JobStatus.TRANSCRIBING: [JobStatus.DOWNLOADING, JobStatus.TRANSCRIBING],
        JobStatus.ANALYZING_FRAMES: [
            JobStatus.DOWNLOADING,
            JobStatus.TRANSCRIBING,
            JobStatus.ANALYZING_FRAMES,
        ],
        JobStatus.GENERATING_NOTE: [
            JobStatus.DOWNLOADING,
            JobStatus.TRANSCRIBING,
            JobStatus.ANALYZING_FRAMES,
            JobStatus.GENERATING_NOTE,
        ],
        JobStatus.GENERATING_PPT: [
            JobStatus.DOWNLOADING,
            JobStatus.TRANSCRIBING,
            JobStatus.ANALYZING_FRAMES,
            JobStatus.GENERATING_NOTE,
            JobStatus.GENERATING_PPT,
        ],
    }[target]
    for status in path:
        _set_status(session, job_id, status)


@pytest.mark.parametrize(
    "status",
    [JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELLED],
)
def test_cancel_illegal_from_terminal_or_failed_409(client, auth_headers, session, status):
    headers_a, _ = auth_headers
    job_id = _make_url_job(client, headers_a)
    if status is JobStatus.DONE:
        _advance_to(session, job_id, JobStatus.GENERATING_PPT)
        _set_status(session, job_id, JobStatus.DONE)
    elif status is JobStatus.FAILED:
        _set_status(session, job_id, JobStatus.FAILED)
    else:
        _set_status(session, job_id, JobStatus.CANCELLED)
    resp = client.post(f"/api/jobs/{job_id}/cancel", headers=headers_a)
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "illegal_transition"
    # Status unchanged by the rejected cancel.
    assert session.get(Job, job_id).status is status


# --- retry -----------------------------------------------------------------


def test_retry_failed_back_to_pending_and_enqueued(client, auth_headers, session, enqueue_mock):
    headers_a, _ = auth_headers
    job_id = _make_url_job(client, headers_a)
    enqueue_mock.clear()
    _set_status(session, job_id, JobStatus.FAILED, "whisper exploded")
    # Stale failure fields must not survive the retry (2027-01-01).
    job = session.get(Job, job_id)
    job.error_code = "worker_error"
    job.error_detail = "RuntimeError: whisper exploded"
    session.commit()

    resp = client.post(f"/api/jobs/{job_id}/retry", headers=headers_a)
    assert resp.status_code == 200
    assert resp.json()["status"] == "pending"
    # The retry ran in the app's own session; drop this fixture session's
    # identity-map copies so the assertions read the committed DB state.
    session.expire_all()
    row = session.get(Job, job_id)
    assert row.status is JobStatus.PENDING
    assert row.error_code is None
    assert row.error_detail is None
    assert enqueue_mock == [("process_job", (job_id,), {"job_timeout": 600})]


def test_retry_pending_409(client, auth_headers):
    headers_a, _ = auth_headers
    job_id = _make_url_job(client, headers_a)
    resp = client.post(f"/api/jobs/{job_id}/retry", headers=headers_a)
    assert resp.status_code == 409


def test_retry_done_409(client, auth_headers, session):
    headers_a, _ = auth_headers
    job_id = _make_url_job(client, headers_a)
    _advance_to(session, job_id, JobStatus.GENERATING_PPT)
    _set_status(session, job_id, JobStatus.DONE)
    assert client.post(f"/api/jobs/{job_id}/retry", headers=headers_a).status_code == 409


def test_retry_queue_down_keeps_failed_and_502(
    client, auth_headers, session, monkeypatch
):
    headers_a, _ = auth_headers
    job_id = _make_url_job(client, headers_a)
    _set_status(session, job_id, JobStatus.FAILED)

    def _boom(task, *args, **kwargs):
        raise ConnectionError("redis is down")

    monkeypatch.setattr("backend.app.queue.enqueue", _boom)
    resp = client.post(f"/api/jobs/{job_id}/retry", headers=headers_a)
    assert resp.status_code == 502
    assert resp.json()["detail"]["code"] == "queue_unavailable"
    session.expire_all()
    assert session.get(Job, job_id).status is JobStatus.FAILED
