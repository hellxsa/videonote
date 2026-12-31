"""POST /api/jobs/url: sanitization, platform detection, quota, dispatch."""
from __future__ import annotations

import pytest

from backend.app import jobs as jobs_mod
from backend.app.models import Job, SourceType

YOUTUBE = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def _create(client, headers, url):
    return client.post("/api/jobs/url", json={"url": url}, headers=headers)


def test_youtube_url_job_ok(client, auth_headers, enqueue_mock, data_dir, session):
    headers_a, _ = auth_headers
    resp = _create(client, headers_a, YOUTUBE)
    assert resp.status_code == 201
    job_id = resp.json()["job_id"]

    assert enqueue_mock == [("process_job", (job_id,), {"job_timeout": 600})]
    job = session.get(Job, job_id)
    assert job is not None
    assert job.source_type is SourceType.URL
    assert job.platform == "youtube"
    assert job.status.value == "pending"
    assert (data_dir / "jobs" / job_id / "raw").is_dir()
    assert (data_dir / "jobs" / job_id / "gen").is_dir()


def test_bilibili_url_job_ok(client, auth_headers, enqueue_mock):
    headers_a, _ = auth_headers
    resp = _create(client, headers_a, "https://www.bilibili.com/video/BV1xx411c7mD")
    assert resp.status_code == 201
    assert resp.json()["job_id"]
    assert enqueue_mock and enqueue_mock[0][1][0] == resp.json()["job_id"]


def test_generic_url_allowed(client, auth_headers):
    headers_a, _ = auth_headers
    resp = _create(client, headers_a, "https://example.com/videos/lecture.mp4")
    assert resp.status_code == 201


def test_url_userinfo_credentials_stripped(client, auth_headers, session):
    headers_a, _ = auth_headers
    resp = _create(client, headers_a, "https://user:secret@www.youtube.com/watch?v=x")
    assert resp.status_code == 201
    job = session.get(Job, resp.json()["job_id"])
    assert job.source_ref == "https://www.youtube.com/watch?v=x"
    assert "secret" not in job.source_ref


@pytest.mark.parametrize(
    "url",
    [
        "https://www.douyin.com/video/7000000000000000000",
        "https://www.xiaohongshu.com/explore/abc",
        "https://v.kuaishou.com/abc123",
        "https://www.xiaoyuzhoufm.com/episode/abc",
        "https://www.tiktok.com/@user/video/123",
    ],
)
def test_login_gated_platforms_422(client, auth_headers, url):
    headers_a, _ = auth_headers
    resp = _create(client, headers_a, url)
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["code"] == "platform_unsupported"
    assert "login" in detail["message"].lower()


def test_non_http_scheme_422(client, auth_headers):
    headers_a, _ = auth_headers
    resp = _create(client, headers_a, "ftp://example.com/video.mp4")
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "platform_unsupported"


def test_quota_exhausted_403(client, auth_headers, session):
    from backend.app.models import User

    headers_a, _ = auth_headers
    user = session.query(User).filter(User.email == "alice@example.com").one()
    user.quota_jobs = 0
    session.commit()
    resp = _create(client, headers_a, YOUTUBE)
    assert resp.status_code == 403
    assert resp.json()["detail"]["code"] == "quota_exceeded"


def test_queue_unavailable_502_and_nothing_started(
    client, auth_headers, data_dir, session, monkeypatch
):
    headers_a, _ = auth_headers

    def _boom(task, *args, **kwargs):
        raise ConnectionError("redis is down")

    monkeypatch.setattr("backend.app.queue.enqueue", _boom)
    resp = _create(client, headers_a, YOUTUBE)
    assert resp.status_code == 502
    assert resp.json()["detail"]["code"] == "queue_unavailable"
    # The job row and its quota increment are gone; no orphan data dir.
    assert session.query(Job).count() == 0
    from backend.app.models import User

    user = session.query(User).filter(User.email == "alice@example.com").one()
    assert user.quota_used == 0
    assert list((data_dir / "jobs").iterdir()) == []


def test_detect_platform_unit():
    assert jobs_mod.detect_platform("youtu.be") == "youtube"
    assert jobs_mod.detect_platform("m.bilibili.com") == "bilibili"
    assert jobs_mod.detect_platform("example.com") == "generic"
