"""POST /api/jobs/upload: streaming ingest, size cap, filename sanitization."""
from __future__ import annotations

from backend.app.config import settings
from backend.app.models import Job, SourceType, User


def _upload(client, headers, filename, content, mime="video/mp4"):
    return client.post(
        "/api/jobs/upload",
        files={"file": (filename, content, mime)},
        headers=headers,
    )


def test_small_upload_ok(client, auth_headers, enqueue_mock, data_dir, session):
    headers_a, _ = auth_headers
    payload = b"fake-video-bytes" * 10
    resp = _upload(client, headers_a, "clip.mp4", payload)
    assert resp.status_code == 201
    job_id = resp.json()["job_id"]

    assert enqueue_mock == [("process_job", (job_id,), {"job_timeout": 600})]
    job = session.get(Job, job_id)
    assert job.source_type is SourceType.UPLOAD
    assert job.source_ref == "clip.mp4"
    assert job.status.value == "pending"
    stored = data_dir / "jobs" / job_id / "raw" / "clip.mp4"
    assert stored.is_file()
    assert stored.read_bytes() == payload


def test_oversize_upload_413_and_nothing_survives(
    client, auth_headers, data_dir, session, monkeypatch
):
    headers_a, _ = auth_headers
    monkeypatch.setattr(settings, "max_upload_bytes", 64)
    resp = _upload(client, headers_a, "big.mp4", b"x" * 500)
    assert resp.status_code == 413
    assert resp.json()["detail"]["code"] == "file_too_large"
    # Job row, quota increment and partial files all gone.
    assert session.query(Job).count() == 0
    user = session.query(User).filter(User.email == "alice@example.com").one()
    assert user.quota_used == 0
    assert list((data_dir / "jobs").iterdir()) == []


def test_bad_extension_422(client, auth_headers):
    headers_a, _ = auth_headers
    resp = _upload(client, headers_a, "payload.exe", b"MZ...")
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "unsupported_extension"


def test_traversal_filename_sanitized_to_basename(client, auth_headers, data_dir, session):
    headers_a, _ = auth_headers
    resp = _upload(client, headers_a, "../../etc/passwd.mp4", b"data")
    assert resp.status_code == 201
    job_id = resp.json()["job_id"]
    job = session.get(Job, job_id)
    assert job.source_ref == "passwd.mp4"
    assert (data_dir / "jobs" / job_id / "raw" / "passwd.mp4").is_file()
    # Nothing was written outside the job dir.
    assert not (data_dir / "etc").exists()


def test_backslash_traversal_sanitized(client, auth_headers, data_dir, session):
    headers_a, _ = auth_headers
    resp = _upload(client, headers_a, "..\\..\\evil.mp4", b"data")
    assert resp.status_code == 201
    job = session.get(Job, resp.json()["job_id"])
    assert job.source_ref == "evil.mp4"


def test_control_chars_stripped_from_filename(client, auth_headers, session):
    from backend.app.jobs import sanitize_filename

    # NUL does not survive multipart transport (httpx percent-encodes it),
    # so the raw case is checked at the unit level.
    assert sanitize_filename("we\x00ird\x1b.mp4") == "weird.mp4"
    headers_a, _ = auth_headers
    resp = _upload(client, headers_a, "we\x1brd.mp4", b"data")
    assert resp.status_code == 201
    job = session.get(Job, resp.json()["job_id"])
    assert job.source_ref == "werd.mp4"


def test_empty_filename_422(client, auth_headers):
    headers_a, _ = auth_headers
    resp = _upload(client, headers_a, "   ", b"data")
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "invalid_filename"
