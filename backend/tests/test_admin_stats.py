"""Admin cost-stats endpoint (WP-9): auth gate + aggregation.

Aggregation fixtures build artifact rows the way the note/ppt stages
write them (token split + wall_time_s in meta), including the
double-count trap: slides_json carries the SAME token meta as pptx and
must not be summed.
"""
from __future__ import annotations

import uuid

from backend.app.config import settings
from backend.app.models import Artifact, ArtifactKind, Job, JobStatus, SourceType, User

NOTE_META = {
    "chars": 100,
    "llm_calls": 2,
    "wall_time_s": 3.5,
    "prompt_tokens": 100,
    "completion_tokens": 50,
    "reasoning_tokens": 10,
    "total_tokens": 160,
}
PPTX_META = {
    "slides": 5,
    "theme": "dark",
    "wall_time_s": 2.0,
    "prompt_tokens": 150,
    "completion_tokens": 40,
    "reasoning_tokens": 10,
    "total_tokens": 200,
}
# The ppt stage copies the token meta onto slides_json too — summing both
# would double-count; the endpoint sums note_md + pptx only.
SLIDES_META = dict(PPTX_META)


def _seed_fixture(session, *, with_files: bool = True) -> dict:
    """One done job with note/pptx/slides artifacts (+ optional files)."""
    user = User(email=f"stats-{uuid.uuid4().hex[:12]}@example.com", password_hash="x")
    session.add(user)
    session.flush()
    done = Job(
        user_id=user.id,
        source_type=SourceType.URL,
        source_ref="https://www.youtube.com/watch?v=stats",
        platform="youtube",
        status=JobStatus.DONE,
    )
    failed = Job(
        user_id=user.id,
        source_type=SourceType.URL,
        source_ref="https://www.youtube.com/watch?v=stats2",
        platform="youtube",
        status=JobStatus.FAILED,
    )
    pending = Job(
        user_id=user.id,
        source_type=SourceType.UPLOAD,
        source_ref="clip.mp4",
        status=JobStatus.PENDING,
    )
    session.add_all([done, failed, pending])
    session.flush()

    for job, kind, meta in (
        (done, ArtifactKind.NOTE_MD, NOTE_META),
        (done, ArtifactKind.PPTX, PPTX_META),
        (done, ArtifactKind.SLIDES_JSON, SLIDES_META),
        (done, ArtifactKind.SRT, {"segments": 10}),
    ):
        session.add(
            Artifact(
                job_id=job.id,
                kind=kind,
                path=f"gen/{kind.value}.bin",
                meta=meta,
                size_bytes=0,
            )
        )
    session.commit()

    if with_files:
        job_dir = settings.data_dir / "jobs" / done.id / "raw"
        job_dir.mkdir(parents=True)
        (job_dir / "video.mp4").write_bytes(b"x" * 100)
        (job_dir / "audio.mp3").write_bytes(b"y" * 50)
    return {"done": done.id, "failed": failed.id, "pending": pending.id}


def _get(client, monkeypatch, token: str | None, headers: dict | None = None):
    monkeypatch.setattr(settings, "admin_token", token or "")
    return client.get("/api/admin/stats", headers=headers or {})


def test_unset_token_disables_endpoint_404(client, data_dir, monkeypatch):
    resp = _get(client, monkeypatch, None, headers={"X-Admin-Token": "anything"})
    assert resp.status_code == 404


def test_wrong_and_missing_token_401(client, data_dir, monkeypatch, session):
    _seed_fixture(session, with_files=False)
    resp = _get(client, monkeypatch, "secret-token")
    assert resp.status_code == 401
    resp = _get(client, monkeypatch, "secret-token", headers={"X-Admin-Token": "wrong"})
    assert resp.status_code == 401


def test_stats_aggregate_from_fixtures(client, data_dir, monkeypatch, session):
    _seed_fixture(session)
    resp = _get(client, monkeypatch, "secret-token", headers={"X-Admin-Token": "secret-token"})
    assert resp.status_code == 200, resp.text
    body = resp.json()

    assert body["jobs_by_status"] == {"done": 1, "failed": 1, "pending": 1}
    assert body["artifacts_by_kind"] == {
        "note_md": 1,
        "pptx": 1,
        "slides_json": 1,
        "srt": 1,
    }
    # note_md + pptx only: slides_json's identical meta is NOT summed.
    assert body["llm_tokens"] == {
        "prompt_tokens": 250,
        "completion_tokens": 90,
        "reasoning_tokens": 20,
        "total_tokens": 360,
        "llm_wall_time_s": 5.5,
    }
    assert body["storage_bytes"] == 150


def test_stats_empty_database(client, data_dir, monkeypatch):
    resp = _get(client, monkeypatch, "t", headers={"X-Admin-Token": "t"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["jobs_by_status"] == {}
    assert body["artifacts_by_kind"] == {}
    assert body["llm_tokens"]["total_tokens"] == 0
    assert body["storage_bytes"] == 0
