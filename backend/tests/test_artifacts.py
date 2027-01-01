"""Artifact listing and content download, including the traversal guard."""
from __future__ import annotations

from backend.app.models import Artifact, ArtifactKind, Job

YOUTUBE = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def _make_job(client, headers):
    resp = client.post("/api/jobs/url", json={"url": YOUTUBE}, headers=headers)
    assert resp.status_code == 201
    return resp.json()["job_id"]


def _register_artifact(session, job_id, kind, path, mime, size):
    artifact = Artifact(
        job_id=job_id, kind=kind, path=path, mime=mime, size_bytes=size, meta={}
    )
    session.add(artifact)
    session.commit()
    return artifact


def test_list_artifacts_empty_then_registered(client, auth_headers, enqueue_mock, session):
    headers_a, _ = auth_headers
    job_id = _make_job(client, headers_a)
    assert client.get(f"/api/jobs/{job_id}/artifacts", headers=headers_a).json()["items"] == []

    _register_artifact(session, job_id, ArtifactKind.NOTE_MD, "gen/note.md", "text/markdown", 12)
    items = client.get(f"/api/jobs/{job_id}/artifacts", headers=headers_a).json()["items"]
    assert len(items) == 1
    assert items[0]["kind"] == "note_md"
    assert items[0]["download_url"] == f"/api/jobs/{job_id}/artifacts/note_md/content"


def test_artifact_content_served(client, auth_headers, enqueue_mock, data_dir, session):
    headers_a, _ = auth_headers
    job_id = _make_job(client, headers_a)
    note = data_dir / "jobs" / job_id / "gen" / "note.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("# Notes\nhello", encoding="utf-8")
    _register_artifact(session, job_id, ArtifactKind.NOTE_MD, "gen/note.md", "text/markdown", 14)

    resp = client.get(f"/api/jobs/{job_id}/artifacts/note_md/content", headers=headers_a)
    assert resp.status_code == 200
    assert resp.text == "# Notes\nhello"
    assert resp.headers["content-type"].startswith("text/markdown")


def test_pptx_served_as_attachment(client, auth_headers, enqueue_mock, data_dir, session):
    headers_a, _ = auth_headers
    job_id = _make_job(client, headers_a)
    deck = data_dir / "jobs" / job_id / "gen" / "deck.pptx"
    deck.parent.mkdir(parents=True, exist_ok=True)
    deck.write_bytes(b"PK\x03\x04fake-pptx")
    _register_artifact(
        session, job_id, ArtifactKind.PPTX, "gen/deck.pptx",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation", 12,
    )

    resp = client.get(f"/api/jobs/{job_id}/artifacts/pptx/content", headers=headers_a)
    assert resp.status_code == 200
    assert "attachment" in resp.headers["content-disposition"]
    assert "deck.pptx" in resp.headers["content-disposition"]


def test_traversal_path_swapped_in_db_400(client, auth_headers, enqueue_mock, data_dir, session):
    headers_a, _ = auth_headers
    job_id = _make_job(client, headers_a)
    # A file outside the job dir, plus an artifact row pointing at it via ../
    outside = data_dir / "jobs" / "secret.md"
    outside.write_text("not yours", encoding="utf-8")
    _register_artifact(session, job_id, ArtifactKind.NOTE_MD, "../secret.md", "text/markdown", 9)

    resp = client.get(f"/api/jobs/{job_id}/artifacts/note_md/content", headers=headers_a)
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "path_forbidden"


def test_absolute_path_outside_job_dir_400(client, auth_headers, enqueue_mock, session):
    headers_a, _ = auth_headers
    job_id = _make_job(client, headers_a)
    _register_artifact(session, job_id, ArtifactKind.SRT, "/etc/hosts", "text/plain", 100)

    resp = client.get(f"/api/jobs/{job_id}/artifacts/srt/content", headers=headers_a)
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "path_forbidden"


def test_artifact_row_without_file_404(client, auth_headers, enqueue_mock, session):
    headers_a, _ = auth_headers
    job_id = _make_job(client, headers_a)
    _register_artifact(session, job_id, ArtifactKind.VTT, "gen/transcript.vtt", "text/vtt", 5)
    resp = client.get(f"/api/jobs/{job_id}/artifacts/vtt/content", headers=headers_a)
    assert resp.status_code == 404
    assert resp.json()["detail"]["code"] == "artifact_missing"


def test_unknown_kind_422(client, auth_headers, enqueue_mock):
    headers_a, _ = auth_headers
    job_id = _make_job(client, headers_a)
    resp = client.get(f"/api/jobs/{job_id}/artifacts/notakind/content", headers=headers_a)
    assert resp.status_code == 422


def test_artifacts_other_user_404(client, auth_headers, enqueue_mock):
    headers_a, headers_b = auth_headers
    job_id = _make_job(client, headers_a)
    assert client.get(f"/api/jobs/{job_id}/artifacts", headers=headers_b).status_code == 404
    assert (
        client.get(f"/api/jobs/{job_id}/artifacts/note_md/content", headers=headers_b).status_code
        == 404
    )


def test_list_artifacts_exposes_meta(client, auth_headers, enqueue_mock, session):
    """WP-8 results page reads frame paths and PPT stats from artifact meta."""
    headers_a, _ = auth_headers
    job_id = _make_job(client, headers_a)
    meta = {"frames": ["/data/jobs/x/gen/frames/frame_00_00.jpg"], "count": 1, "max_frames": 60}
    artifact = Artifact(
        job_id=job_id, kind=ArtifactKind.FRAMES, path="gen/frames",
        mime="application/octet-stream", size_bytes=10, meta=meta,
    )
    session.add(artifact)
    session.commit()

    items = client.get(f"/api/jobs/{job_id}/artifacts", headers=headers_a).json()["items"]
    assert items[0]["meta"] == meta


def test_note_md_served_as_attachment_with_title_filename(
    client, auth_headers, enqueue_mock, data_dir, session
):
    """2027-01-01 (user request): notes export as .md documents —
    attachment disposition with the job title as a self-describing
    filename (Starlette RFC 5987-encodes the non-ASCII parts)."""
    headers_a, _ = auth_headers
    job_id = _make_job(client, headers_a)
    note = data_dir / "jobs" / job_id / "gen" / "note.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("# 笔记\n内容", encoding="utf-8")
    _register_artifact(session, job_id, ArtifactKind.NOTE_MD, "gen/note.md", "text/markdown", 10)
    job = session.get(Job, job_id)
    job.title = "MAGI-2 真能用了！16G 显存"
    session.commit()

    resp = client.get(f"/api/jobs/{job_id}/artifacts/note_md/content", headers=headers_a)
    assert resp.status_code == 200
    disp = resp.headers["content-disposition"]
    assert "attachment" in disp
    assert "filename*=utf-8''" in disp  # non-ASCII title -> RFC 5987 form
    assert disp.endswith(".md")
    # The body stays fetch-readable for the note tab's inline rendering.
    assert resp.text == "# 笔记\n内容"


def test_note_md_filename_falls_back_without_title(
    client, auth_headers, enqueue_mock, data_dir, session
):
    headers_a, _ = auth_headers
    job_id = _make_job(client, headers_a)  # title unset (worker fills it later)
    note = data_dir / "jobs" / job_id / "gen" / "note.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("# t", encoding="utf-8")
    _register_artifact(session, job_id, ArtifactKind.NOTE_MD, "gen/note.md", "text/markdown", 4)

    resp = client.get(f"/api/jobs/{job_id}/artifacts/note_md/content", headers=headers_a)
    assert resp.status_code == 200
    assert resp.headers["content-disposition"].endswith('filename="note.md"')
