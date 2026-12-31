"""WP-8 serving endpoints: per-frame images and Range-capable source media."""
from __future__ import annotations

YOUTUBE = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def _make_url_job(client, headers):
    resp = client.post("/api/jobs/url", json={"url": YOUTUBE}, headers=headers)
    assert resp.status_code == 201
    return resp.json()["job_id"]


def _write(path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


# --- GET /api/jobs/{id}/frames/{filename} ---------------------------------


def test_frame_served_as_jpeg(client, auth_headers, enqueue_mock, data_dir):
    headers_a, _ = auth_headers
    job_id = _make_url_job(client, headers_a)
    payload = b"\xff\xd8\xff\xe9fake-jpeg-bytes"
    _write(data_dir / "jobs" / job_id / "gen" / "frames" / "frame_00_04.jpg", payload)

    resp = client.get(f"/api/jobs/{job_id}/frames/frame_00_04.jpg", headers=headers_a)
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/jpeg"
    assert resp.content == payload


def test_frame_missing_file_404(client, auth_headers, enqueue_mock, data_dir):
    headers_a, _ = auth_headers
    job_id = _make_url_job(client, headers_a)
    (data_dir / "jobs" / job_id / "gen" / "frames").mkdir(parents=True, exist_ok=True)

    resp = client.get(f"/api/jobs/{job_id}/frames/frame_01_02.jpg", headers=headers_a)
    assert resp.status_code == 404
    assert resp.json()["detail"]["code"] == "artifact_missing"


def test_frame_traversal_name_rejected(client, auth_headers, enqueue_mock, data_dir):
    headers_a, _ = auth_headers
    job_id = _make_url_job(client, headers_a)
    # A secret frame outside gen/frames/ plus names that try to reach it.
    _write(data_dir / "jobs" / "secret.jpg", b"secret-bytes")
    (data_dir / "jobs" / job_id / "gen" / "frames").mkdir(parents=True, exist_ok=True)

    for bad_name in ("..%2Fsecret.jpg", "..%5Csecret.jpg", "%2E%2E/secret.jpg"):
        resp = client.get(f"/api/jobs/{job_id}/frames/{bad_name}", headers=headers_a)
        assert resp.status_code in (400, 404), bad_name
        assert resp.content != b"secret-bytes", bad_name


def test_frame_non_owner_404(client, auth_headers, enqueue_mock, data_dir):
    headers_a, headers_b = auth_headers
    job_id = _make_url_job(client, headers_a)
    _write(data_dir / "jobs" / job_id / "gen" / "frames" / "frame_00_00.jpg", b"x")

    resp = client.get(f"/api/jobs/{job_id}/frames/frame_00_00.jpg", headers=headers_b)
    assert resp.status_code == 404  # no existence leak
    assert resp.json()["detail"]["code"] == "job_not_found"


# --- GET /api/jobs/{id}/media ----------------------------------------------


def _make_media_job(client, headers, data_dir, payload: bytes = bytes(range(256)) * 40):
    """A URL job whose raw/ holds one 10240-byte mp4."""
    job_id = _make_url_job(client, headers)
    path = data_dir / "jobs" / job_id / "raw" / "source.mp4"
    _write(path, payload)
    return job_id, payload


def test_media_full_response_advertises_ranges(client, auth_headers, enqueue_mock, data_dir):
    headers_a, _ = auth_headers
    job_id, payload = _make_media_job(client, headers_a, data_dir)

    resp = client.get(f"/api/jobs/{job_id}/media", headers=headers_a)
    assert resp.status_code == 200
    assert resp.headers["accept-ranges"] == "bytes"
    assert resp.headers["content-type"].startswith("video/mp4")
    assert resp.content == payload


def test_media_bounded_range_206(client, auth_headers, enqueue_mock, data_dir):
    headers_a, _ = auth_headers
    job_id, payload = _make_media_job(client, headers_a, data_dir)

    resp = client.get(f"/api/jobs/{job_id}/media",
                      headers={**headers_a, "Range": "bytes=10-19"})
    assert resp.status_code == 206
    assert resp.headers["content-range"] == f"bytes 10-19/{len(payload)}"
    assert resp.headers["content-length"] == "10"
    assert resp.content == payload[10:20]


def test_media_open_ended_and_suffix_ranges(client, auth_headers, enqueue_mock, data_dir):
    headers_a, _ = auth_headers
    job_id, payload = _make_media_job(client, headers_a, data_dir)
    size = len(payload)

    resp = client.get(f"/api/jobs/{job_id}/media",
                      headers={**headers_a, "Range": "bytes=100-"})
    assert resp.status_code == 206
    assert resp.headers["content-range"] == f"bytes 100-{size - 1}/{size}"
    assert resp.content == payload[100:]

    resp = client.get(f"/api/jobs/{job_id}/media",
                      headers={**headers_a, "Range": "bytes=-20"})
    assert resp.status_code == 206
    assert resp.headers["content-range"] == f"bytes {size - 20}-{size - 1}/{size}"
    assert resp.content == payload[-20:]


def test_media_range_beyond_end_clamped(client, auth_headers, enqueue_mock, data_dir):
    headers_a, _ = auth_headers
    job_id, payload = _make_media_job(client, headers_a, data_dir)

    resp = client.get(f"/api/jobs/{job_id}/media",
                      headers={**headers_a, "Range": f"bytes=0-{len(payload) + 999}"})
    assert resp.status_code == 206
    assert resp.headers["content-range"] == f"bytes 0-{len(payload) - 1}/{len(payload)}"
    assert resp.content == payload


def test_media_unsatisfiable_range_416(client, auth_headers, enqueue_mock, data_dir):
    headers_a, _ = auth_headers
    job_id, payload = _make_media_job(client, headers_a, data_dir)

    resp = client.get(f"/api/jobs/{job_id}/media",
                      headers={**headers_a, "Range": "bytes=999999-"})
    assert resp.status_code == 416
    assert resp.headers["content-range"] == f"bytes */{len(payload)}"


def test_media_multiple_ranges_multipart_206(client, auth_headers, enqueue_mock, data_dir):
    headers_a, _ = auth_headers
    job_id, payload = _make_media_job(client, headers_a, data_dir)

    resp = client.get(f"/api/jobs/{job_id}/media",
                      headers={**headers_a, "Range": "bytes=0-1,4-5"})
    assert resp.status_code == 206
    assert resp.headers["content-type"].startswith("multipart/byteranges")
    assert b"bytes 0-1/" in resp.content
    assert payload[0:2] in resp.content
    assert payload[4:6] in resp.content


def test_media_malformed_range_400(client, auth_headers, enqueue_mock, data_dir):
    headers_a, _ = auth_headers
    job_id, _ = _make_media_job(client, headers_a, data_dir)

    resp = client.get(f"/api/jobs/{job_id}/media",
                      headers={**headers_a, "Range": "bytes=abc"})
    assert resp.status_code == 400


def test_media_non_owner_404(client, auth_headers, enqueue_mock, data_dir):
    headers_a, headers_b = auth_headers
    job_id, _ = _make_media_job(client, headers_a, data_dir)

    resp = client.get(f"/api/jobs/{job_id}/media", headers=headers_b)
    assert resp.status_code == 404
    assert resp.json()["detail"]["code"] == "job_not_found"


def test_media_missing_404(client, auth_headers, enqueue_mock, data_dir):
    headers_a, _ = auth_headers
    job_id = _make_url_job(client, headers_a)  # nothing written under raw/

    resp = client.get(f"/api/jobs/{job_id}/media", headers=headers_a)
    assert resp.status_code == 404
    assert resp.json()["detail"]["code"] == "media_not_found"


def test_media_upload_job_served_from_source_ref(client, auth_headers, enqueue_mock, data_dir):
    headers_a, _ = auth_headers
    payload = b"fake-upload-media"
    resp = client.post(
        "/api/jobs/upload",
        files={"file": ("clip.mp4", payload, "video/mp4")},
        headers=headers_a,
    )
    assert resp.status_code == 201
    job_id = resp.json()["job_id"]

    media = client.get(f"/api/jobs/{job_id}/media", headers=headers_a)
    assert media.status_code == 200
    assert media.content == payload


def test_media_prefers_video_over_audio_sidecars(client, auth_headers, enqueue_mock, data_dir):
    headers_a, _ = auth_headers
    job_id = _make_url_job(client, headers_a)
    raw = data_dir / "jobs" / job_id / "raw"
    _write(raw / "cover.jpg", b"not-media")
    _write(raw / "video.mp4", b"mp4-bytes")
    _write(raw / "audio.m4a", b"m4a-bytes")

    resp = client.get(f"/api/jobs/{job_id}/media", headers=headers_a)
    assert resp.status_code == 200
    assert resp.content == b"mp4-bytes"
