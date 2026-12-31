"""Per-user concurrent job cap (WP-9): settings.max_concurrent_jobs_per_user.

Active statuses (PENDING/DOWNLOADING/TRANSCRIBING/ANALYZING_FRAMES/
GENERATING_NOTE/GENERATING_PPT) count toward the cap; terminal statuses
(DONE/FAILED/CANCELLED) do not. Both creation paths (URL + upload) and
the retry path enforce it: retry re-enters an active status, so letting
it bypass the cap would let a user hold more concurrent jobs than the
limit allows.
"""
from __future__ import annotations

from sqlalchemy import select

from backend.app.models import Job, JobStatus, SourceType, User

_URL = "https://www.youtube.com/watch?v=cap-{n}"


def _create_url(client, headers, n: int):
    return client.post("/api/jobs/url", json={"url": _URL.format(n=n)}, headers=headers)


def _user_id(session, email: str) -> str:
    return session.scalars(select(User.id).where(User.email == email)).one()


def test_two_active_then_429(client, auth_headers, enqueue_mock, data_dir):
    headers_a, _ = auth_headers
    assert _create_url(client, headers_a, 1).status_code == 201
    assert _create_url(client, headers_a, 2).status_code == 201

    resp = _create_url(client, headers_a, 3)
    assert resp.status_code == 429
    detail = resp.json()["detail"]
    assert detail["code"] == "too_many_active_jobs"
    assert "limit 2" in detail["message"]


def test_cancel_frees_a_slot(client, auth_headers, enqueue_mock, data_dir):
    headers_a, _ = auth_headers
    first = _create_url(client, headers_a, 1).json()["job_id"]
    _create_url(client, headers_a, 2)
    assert _create_url(client, headers_a, 3).status_code == 429

    cancel = client.post(f"/api/jobs/{first}/cancel", headers=headers_a)
    assert cancel.status_code == 200

    assert _create_url(client, headers_a, 4).status_code == 201


def test_terminal_statuses_do_not_count(client, auth_headers, enqueue_mock, data_dir, session):
    headers_a, _ = auth_headers
    # One active job plus terminal-status jobs: only the active one counts.
    assert _create_url(client, headers_a, 1).status_code == 201
    user_id = _user_id(session, "alice@example.com")
    for status in (JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELLED):
        session.add(
            Job(
                user_id=user_id,
                source_type=SourceType.URL,
                source_ref="https://www.youtube.com/watch?v=terminal",
                platform="youtube",
                status=status,
            )
        )
    session.commit()

    assert _create_url(client, headers_a, 2).status_code == 201
    assert _create_url(client, headers_a, 3).status_code == 429


def test_upload_path_enforces_cap(client, auth_headers, enqueue_mock, data_dir):
    headers_a, _ = auth_headers

    def upload(n: int):
        return client.post(
            "/api/jobs/upload",
            files={"file": (f"clip{n}.mp4", b"fake-video-bytes", "video/mp4")},
            headers=headers_a,
        )

    assert upload(1).status_code == 201
    assert upload(2).status_code == 201
    resp = upload(3)
    assert resp.status_code == 429
    assert resp.json()["detail"]["code"] == "too_many_active_jobs"


def test_retry_respects_cap(client, auth_headers, enqueue_mock, data_dir, session):
    """A FAILED job cannot be retried while the user already holds `cap` active jobs."""
    headers_a, _ = auth_headers
    assert _create_url(client, headers_a, 1).status_code == 201
    assert _create_url(client, headers_a, 2).status_code == 201

    # A third job that died (FAILED) — inserted directly: the API cannot
    # produce this state without first exceeding the cap.
    failed = Job(
        user_id=_user_id(session, "alice@example.com"),
        source_type=SourceType.URL,
        source_ref="https://www.youtube.com/watch?v=dead",
        platform="youtube",
        status=JobStatus.FAILED,
    )
    session.add(failed)
    session.commit()

    resp = client.post(f"/api/jobs/{failed.id}/retry", headers=headers_a)
    assert resp.status_code == 429
    assert resp.json()["detail"]["code"] == "too_many_active_jobs"
