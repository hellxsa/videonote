"""Frames stage tests (WP-5). The engine facade (extract) is monkeypatched:
no ffmpeg, no network. The DB is the per-test SQLite file from conftest.
"""
from __future__ import annotations

import threading

import pytest

from backend.app import db as db_mod
from backend.app.models import Artifact, ArtifactKind, Job, JobStatus, SourceType
from backend.workers import frames as frames_mod
from backend.workers import runner
from backend.workers.config import build_job_config
from backend.workers.frames import DONE_MARKER_NAME, ZERO_FRAMES_MESSAGE, stage_frames
from engine.errors import EngineError


def _row(job_id: str) -> Job:
    with db_mod.SessionLocal() as s:
        job = s.get(Job, job_id)
        s.expunge(job)
        return job


def _frames_artifact(job_id: str) -> Artifact | None:
    with db_mod.SessionLocal() as s:
        return s.query(Artifact).filter(
            Artifact.job_id == job_id, Artifact.kind == ArtifactKind.FRAMES
        ).one_or_none()


def _cfg(job_id: str, data_dir):
    return build_job_config(data_dir / "jobs" / job_id)


def _write_raw(job_id: str, data_dir, name: str = "clip.mp4", content: bytes = b"v" * 64):
    raw = data_dir / "jobs" / job_id / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    path = raw / name
    path.write_bytes(content)
    return path


def _stub_extract(monkeypatch, frame_count: int, *, seen=None):
    """Record (cfg, media_path); write frame_count fake jpgs; return them."""

    def fake_extract(cfg, media_path, cancel_event=None):
        if seen is not None:
            seen.append((cfg, str(media_path)))
        frames_dir = cfg.gen_dir / "frames"
        frames_dir.mkdir(parents=True, exist_ok=True)
        frames = []
        for i in range(frame_count):
            frame = frames_dir / f"frame_00_{i:02d}.jpg"
            frame.write_bytes(b"jpg" * (10 + i))
            frames.append(frame)
        return frames

    monkeypatch.setattr(frames_mod, "extract", fake_extract)


def test_frames_registered_with_correct_meta(make_job, monkeypatch, data_dir):
    job_id = make_job()
    raw_path = _write_raw(job_id, data_dir)
    seen: list[tuple] = []
    _stub_extract(monkeypatch, 3, seen=seen)
    cfg = _cfg(job_id, data_dir)

    stage_frames(job_id, cfg, threading.Event())

    assert len(seen) == 1
    assert seen[0][0] is cfg or seen[0][0].job_dir == cfg.job_dir
    assert seen[0][1] == str(raw_path)

    art = _frames_artifact(job_id)
    assert art is not None
    frames_dir = (data_dir / "jobs" / job_id / "gen" / "frames").resolve()
    assert art.path == str(frames_dir)  # absolute, inside the job dir
    assert art.meta["count"] == 3
    assert art.meta["max_frames"] == cfg.max_frames
    assert len(art.meta["frames"]) == 3
    assert all(f.startswith(str(frames_dir)) for f in art.meta["frames"])
    assert art.size_bytes == sum(len(b"jpg" * (10 + i)) for i in range(3))
    assert _row(job_id).status_message == "frames extracted: 3"
    assert (frames_dir / DONE_MARKER_NAME).is_file()


def test_zero_frames_completes_without_artifact(make_job, monkeypatch, data_dir):
    job_id = make_job()
    _write_raw(job_id, data_dir)

    def fake_extract(cfg, media_path, cancel_event=None):
        return []

    monkeypatch.setattr(frames_mod, "extract", fake_extract)

    stage_frames(job_id, _cfg(job_id, data_dir), threading.Event())

    assert _frames_artifact(job_id) is None
    assert _row(job_id).status_message == ZERO_FRAMES_MESSAGE
    # Success is success: the marker is written, resume skips.
    frames_dir = data_dir / "jobs" / job_id / "gen" / "frames"
    assert (frames_dir / DONE_MARKER_NAME).is_file()


@pytest.mark.parametrize("name", ["speech.mp3", "voice.wav", "voice.m4a", "voice.flac"])
def test_audio_only_upload_short_circuits_without_extract(
    make_job, monkeypatch, data_dir, name
):
    job_id = make_job(source_type=SourceType.UPLOAD, source_ref=name)
    _write_raw(job_id, data_dir, name)
    seen: list[tuple] = []

    def boom(cfg, media_path, cancel_event=None):
        seen.append((cfg, media_path))
        raise AssertionError("extract must not run for audio-only sources")

    monkeypatch.setattr(frames_mod, "extract", boom)

    stage_frames(job_id, _cfg(job_id, data_dir), threading.Event())

    assert seen == []
    assert _frames_artifact(job_id) is None
    assert _row(job_id).status_message == ZERO_FRAMES_MESSAGE
    frames_dir = data_dir / "jobs" / job_id / "gen" / "frames"
    assert (frames_dir / DONE_MARKER_NAME).is_file()


def test_url_job_with_audio_only_media_short_circuits(
    make_job, monkeypatch, data_dir
):
    # A URL source whose download produced audio-only media (e.g. a
    # music-only platform source): same zero-frame completion.
    job_id = make_job()
    _write_raw(job_id, data_dir, "song.mp3")

    def boom(cfg, media_path, cancel_event=None):
        raise AssertionError("extract must not run for audio-only media")

    monkeypatch.setattr(frames_mod, "extract", boom)
    stage_frames(job_id, _cfg(job_id, data_dir), threading.Event())

    assert _row(job_id).status_message == ZERO_FRAMES_MESSAGE
    assert _frames_artifact(job_id) is None


def test_skip_on_done_marker_registers_from_disk(make_job, monkeypatch, data_dir):
    job_id = make_job()
    _write_raw(job_id, data_dir)
    cfg = _cfg(job_id, data_dir)
    frames_dir = cfg.gen_dir / "frames"
    frames_dir.mkdir(parents=True)
    for i in range(2):
        (frames_dir / f"frame_00_{i:02d}.jpg").write_bytes(b"jpg-bytes")
    (frames_dir / DONE_MARKER_NAME).write_text("ok\n", encoding="utf-8")

    def boom(cfg, media_path, cancel_event=None):
        raise AssertionError("extract must not run when the done marker exists")

    monkeypatch.setattr(frames_mod, "extract", boom)
    stage_frames(job_id, cfg, threading.Event())

    art = _frames_artifact(job_id)
    assert art is not None
    assert art.meta["count"] == 2
    assert _row(job_id).status_message == "frames extracted: 2"


def test_skip_on_done_marker_without_frames_keeps_message(
    make_job, monkeypatch, data_dir
):
    # Audio-only completion writes the marker too; a resume must not invent
    # frames or overwrite the completed run's message.
    job_id = make_job(source_type=SourceType.UPLOAD, source_ref="speech.mp3")
    _write_raw(job_id, data_dir, "speech.mp3")
    cfg = _cfg(job_id, data_dir)

    def boom(cfg, media_path, cancel_event=None):
        raise AssertionError("extract must not run on resume")

    monkeypatch.setattr(frames_mod, "extract", boom)
    stage_frames(job_id, cfg, threading.Event())  # audio-only completion
    message_after_first = _row(job_id).status_message

    stage_frames(job_id, cfg, threading.Event())  # resume via marker

    assert message_after_first == ZERO_FRAMES_MESSAGE
    assert _row(job_id).status_message == ZERO_FRAMES_MESSAGE
    assert _frames_artifact(job_id) is None


def test_missing_upload_file_raises_stable_code(make_job, monkeypatch, data_dir):
    from backend.workers.download import UploadFileMissingError

    job_id = make_job(source_type=SourceType.UPLOAD, source_ref="gone.mp4")
    with pytest.raises(UploadFileMissingError):
        stage_frames(job_id, _cfg(job_id, data_dir), threading.Event())


def test_extract_error_marks_failed_via_runner(make_job, monkeypatch, data_dir):
    job_id = make_job(status=JobStatus.TRANSCRIBING)
    _write_raw(job_id, data_dir)

    def fake_extract(cfg, media_path, cancel_event=None):
        raise EngineError("decode failed", code="frame_extraction_failed")

    monkeypatch.setattr(frames_mod, "extract", fake_extract)
    runner.process_job(job_id)

    job = _row(job_id)
    assert job.status is JobStatus.FAILED
    assert job.error_code == "frame_extraction_failed"
    assert _frames_artifact(job_id) is None


# ---------------------------------------------------------------------------
# Runner-level: stage order, frames selection for a TRANSCRIBING job, and
# resume-without-flip at ANALYZING_FRAMES (crash mid-frames recovery).
# ---------------------------------------------------------------------------


def test_stage_order_is_download_transcribe_frames():
    from backend.workers import runner

    assert [(s.name, s.from_status, s.to_status) for s in runner.STAGES] == [
        ("download", JobStatus.PENDING, JobStatus.DOWNLOADING),
        ("transcribe", JobStatus.DOWNLOADING, JobStatus.TRANSCRIBING),
        ("frames", JobStatus.TRANSCRIBING, JobStatus.ANALYZING_FRAMES),
        ("note", JobStatus.ANALYZING_FRAMES, JobStatus.GENERATING_NOTE),
        ("ppt", JobStatus.GENERATING_NOTE, JobStatus.GENERATING_PPT),
    ]


def _write_raw_media(job_id: str, data_dir, name: str = "media.mp4") -> None:
    raw = data_dir / "jobs" / job_id / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    (raw / name).write_bytes(b"media-bytes" * 16)


def test_runner_picks_frames_for_transcribing_job(make_job, monkeypatch, data_dir):
    from backend.workers import runner

    job_id = make_job(status=JobStatus.TRANSCRIBING)
    _write_raw_media(job_id, data_dir)
    seen: list[tuple] = []
    _stub_extract(monkeypatch, 2, seen=seen)

    runner.process_job(job_id)

    assert len(seen) == 1
    assert seen[0][1].endswith("media.mp4")
    job = _row(job_id)
    assert job.status is JobStatus.ANALYZING_FRAMES
    assert job.status_message == "frames extracted: 2"


def test_resume_at_analyzing_frames_reruns_frames_without_flip(
    make_job, monkeypatch, data_dir
):
    from backend.workers import runner
    from backend.workers.download import stage_download
    from backend.workers.transcribe import stage_transcribe

    # Crash mid-frames: the job sits at ANALYZING_FRAMES (frames flipped the
    # status at stage start). The sweeper re-enqueues; frames re-runs WITHOUT
    # an illegal ANALYZING_FRAMES -> ANALYZING_FRAMES flip.
    #
    # WP-6 note: with the note stage in STAGES, a job at ANALYZING_FRAMES
    # matches the note stage FRESH (fresh starts win over resumes), and the
    # note stage's frames-crash handoff covers the missing-done-marker case
    # (see test_worker_note.py). Pin the list to the frames era to keep this
    # frames resume regression.
    monkeypatch.setattr(
        runner,
        "STAGES",
        (
            runner.Stage(
                "download", JobStatus.PENDING, JobStatus.DOWNLOADING, stage_download
            ),
            runner.Stage(
                "transcribe",
                JobStatus.DOWNLOADING,
                JobStatus.TRANSCRIBING,
                stage_transcribe,
            ),
            runner.Stage(
                "frames",
                JobStatus.TRANSCRIBING,
                JobStatus.ANALYZING_FRAMES,
                frames_mod.stage_frames,
            ),
        ),
    )
    job_id = make_job(status=JobStatus.ANALYZING_FRAMES)
    _write_raw_media(job_id, data_dir)
    seen: list[str] = []

    def fake_extract(cfg, media_path, cancel_event=None):
        seen.append(job_id)
        return []

    monkeypatch.setattr(frames_mod, "extract", fake_extract)
    runner.process_job(job_id)

    assert seen == [job_id]
    assert _row(job_id).status is JobStatus.ANALYZING_FRAMES  # no flip


def test_cancelled_during_extraction_registers_no_artifact(
    make_job, monkeypatch, data_dir
):
    # Race: the API cancels while extraction is finishing. Terminal row wins.
    job_id = make_job()
    _write_raw(job_id, data_dir)

    def cancel_mid_extract(cfg, media_path, cancel_event=None):
        with db_mod.SessionLocal() as s:
            job = s.get(Job, job_id)
            job.set_status(JobStatus.CANCELLED, "Cancelled by user")
            s.commit()
        frames_dir = cfg.gen_dir / "frames"
        frames_dir.mkdir(parents=True, exist_ok=True)
        frame = frames_dir / "frame_00_00.jpg"
        frame.write_bytes(b"jpg-bytes")
        return [frame]

    monkeypatch.setattr(frames_mod, "extract", cancel_mid_extract)
    stage_frames(job_id, _cfg(job_id, data_dir), threading.Event())

    job = _row(job_id)
    assert job.status is JobStatus.CANCELLED
    assert job.status_message == "Cancelled by user"  # not overwritten
    assert _frames_artifact(job_id) is None
