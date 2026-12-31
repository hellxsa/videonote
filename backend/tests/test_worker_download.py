"""Download stage tests. The engine facade (fetch_url) and ffprobe are
monkeypatched: no network, no real subprocesses.
"""
from __future__ import annotations

import threading

import pytest

from backend.app import db as db_mod
from backend.app.models import Job, JobStatus, SourceType
from backend.workers import download as download_mod
from backend.workers import runner
from backend.workers.config import build_job_config
from backend.workers.download import UploadFileMissingError, stage_download
from engine.download import DownloadResult
from engine.errors import PlatformUnsupportedError
from engine.vendor.exceptions.task import TaskCancelledError


def _row(job_id: str) -> Job:
    with db_mod.SessionLocal() as s:
        job = s.get(Job, job_id)
        s.expunge(job)
        return job


def _cfg(job_id: str, data_dir) -> object:
    return build_job_config(data_dir / "jobs" / job_id)


def _write_media(job_id: str, data_dir, name: str = "media.mp4", content: bytes = b"x" * 128):
    raw = data_dir / "jobs" / job_id / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    path = raw / name
    path.write_bytes(content)
    return path


def test_build_job_config_shares_model_cache(data_dir):
    cfg = build_job_config(data_dir / "jobs" / "abc")
    assert cfg.job_dir == data_dir / "jobs" / "abc"
    # Shared whisper cache — a per-job model dir re-downloads per job (WP-1 footgun).
    assert cfg.model_dir == data_dir / "models"


def test_url_source_calls_fetch_url_and_updates_row(make_job, monkeypatch, data_dir):
    job_id = make_job()
    calls: list[tuple] = []

    def fake_fetch(url, cfg, cancel_event=None):
        calls.append((url, cfg, cancel_event))
        path = _write_media(job_id, data_dir, "jNQXAC9IVRw.mp4")
        return DownloadResult(
            file_path=str(path),
            platform="youtube",
            title="Me at the zoo",
            duration_s=19.0,
        )

    monkeypatch.setattr(download_mod, "fetch_url", fake_fetch)
    stage_download(job_id, _cfg(job_id, data_dir), threading.Event())

    assert len(calls) == 1
    url, cfg, _event = calls[0]
    assert url == "https://www.youtube.com/watch?v=test"
    job = _row(job_id)
    assert job.title == "Me at the zoo"
    assert job.platform == "youtube"
    assert job.duration_s == 19.0
    assert "download complete" in job.status_message  # parked-job message


def _stub_ffprobe_audio(monkeypatch, *, returncode: int = 0, stdout: str = ""):
    """Fake subprocess.run for the ffprobe audio-stream sufficiency probe
    (download-stage tests stay subprocess-free)."""
    import subprocess as _sp

    def fake_run(command, **kwargs):
        return _sp.CompletedProcess(command, returncode, stdout=stdout, stderr="")

    monkeypatch.setattr(download_mod.subprocess, "run", fake_run)


def test_existing_media_file_skips_fetch(make_job, monkeypatch, data_dir):
    job_id = make_job()
    _write_media(job_id, data_dir)
    _stub_ffprobe_audio(monkeypatch, stdout="audio")  # probeable, has audio

    def boom(*args, **kwargs):
        raise AssertionError("fetch_url must be skipped when media already exists")

    monkeypatch.setattr(download_mod, "fetch_url", boom)
    stage_download(job_id, _cfg(job_id, data_dir), threading.Event())

    job = _row(job_id)
    assert job.title is None  # skip path leaves the row untouched


def test_video_only_media_without_sidecar_is_refetched(make_job, monkeypatch, data_dir):
    """2026-12-31 regression: a video-only B站 download (the format-selector
    bug — no audio stream) must NOT satisfy the skip check; a retry re-fetches
    instead of failing at transcription with no_audio_stream forever."""
    job_id = make_job()
    source_ref = _row(job_id).source_ref
    _write_media(job_id, data_dir, "BV1cg2SzkEmT.mp4")
    _stub_ffprobe_audio(monkeypatch, returncode=0, stdout="")  # valid, no audio

    calls: list[str] = []

    def fake_fetch(url, cfg, cancel_event=None):
        calls.append(url)
        path = _write_media(job_id, data_dir, "BV1cg2SzkEmT.mp4")
        return DownloadResult(
            file_path=str(path), platform="bilibili", title="t", duration_s=1.0
        )

    monkeypatch.setattr(download_mod, "fetch_url", fake_fetch)
    stage_download(job_id, _cfg(job_id, data_dir), threading.Event())

    assert calls == [source_ref]


def test_unprobeable_media_is_refetched(make_job, monkeypatch, data_dir):
    """A truncated/partial file (ffprobe fails) must be re-fetched, not kept."""
    job_id = make_job()
    source_ref = _row(job_id).source_ref
    _write_media(job_id, data_dir, "vid.mp4", content=b"truncated" * 8)
    _stub_ffprobe_audio(monkeypatch, returncode=1, stdout="")

    calls: list[str] = []

    def fake_fetch(url, cfg, cancel_event=None):
        calls.append(url)
        path = _write_media(job_id, data_dir, "vid.mp4")
        return DownloadResult(
            file_path=str(path), platform="youtube", title="t", duration_s=1.0
        )

    monkeypatch.setattr(download_mod, "fetch_url", fake_fetch)
    stage_download(job_id, _cfg(job_id, data_dir), threading.Event())

    assert calls == [source_ref]


def test_video_only_media_with_sidecar_skips_fetch(make_job, monkeypatch, data_dir):
    """Video-only media is fine when a subtitle sidecar exists — the job is
    subtitle-first and never needs audio."""
    job_id = make_job()
    _write_media(job_id, data_dir, "vid.mp4")
    raw = data_dir / "jobs" / job_id / "raw"
    (raw / "vid.subtitles.json").write_bytes(b'{"segments": []}')
    _stub_ffprobe_audio(monkeypatch, returncode=0, stdout="")  # no audio stream

    def boom(*args, **kwargs):
        raise AssertionError("fetch_url must be skipped when a sidecar exists")

    monkeypatch.setattr(download_mod, "fetch_url", boom)
    stage_download(job_id, _cfg(job_id, data_dir), threading.Event())

    assert _row(job_id).title is None


def test_incomplete_download_markers_are_not_usable_media(make_job, monkeypatch, data_dir):
    job_id = make_job()
    raw = data_dir / "jobs" / job_id / "raw"
    raw.mkdir(parents=True)
    (raw / "vid.f140.mp4.ytdl").write_bytes(b"partial")
    (raw / "vid.f140.mp4.part").write_bytes(b"partial")
    (raw / "vid.subtitles.json").write_bytes(b"{}")
    calls: list[str] = []

    def fake_fetch(url, cfg, cancel_event=None):
        calls.append(url)
        path = _write_media(job_id, data_dir, "vid.mp4")
        return DownloadResult(
            file_path=str(path), platform="youtube", title="t", duration_s=1.0
        )

    monkeypatch.setattr(download_mod, "fetch_url", fake_fetch)
    stage_download(job_id, _cfg(job_id, data_dir), threading.Event())

    assert calls == ["https://www.youtube.com/watch?v=test"]


def test_platform_unsupported_error_propagates(make_job, monkeypatch, data_dir):
    job_id = make_job()

    def fake_fetch(url, cfg, cancel_event=None):
        raise PlatformUnsupportedError("douyin is out of scope")

    monkeypatch.setattr(download_mod, "fetch_url", fake_fetch)
    with pytest.raises(PlatformUnsupportedError):
        stage_download(job_id, _cfg(job_id, data_dir), threading.Event())


def test_task_cancelled_propagates_from_fetch(make_job, monkeypatch, data_dir):
    job_id = make_job()

    def fake_fetch(url, cfg, cancel_event=None):
        raise TaskCancelledError("stopped")

    monkeypatch.setattr(download_mod, "fetch_url", fake_fetch)
    with pytest.raises(TaskCancelledError):
        stage_download(job_id, _cfg(job_id, data_dir), threading.Event())


def test_upload_source_validates_and_probes_duration(make_job, monkeypatch, data_dir):
    job_id = make_job(source_type=SourceType.UPLOAD, source_ref="clip.mp4")
    _write_media(job_id, data_dir, "clip.mp4", content=b"fake-bytes")
    probe_calls: list[list] = []

    class FakeCompleted:
        stdout = "42.5\n"
        returncode = 0

    def fake_run(cmd, **kwargs):
        probe_calls.append(cmd)
        assert kwargs.get("timeout") == download_mod.FFPROBE_TIMEOUT_S
        return FakeCompleted()

    monkeypatch.setattr(download_mod.subprocess, "run", fake_run)
    stage_download(job_id, _cfg(job_id, data_dir), threading.Event())

    job = _row(job_id)
    assert job.platform == "local"
    assert job.title == "clip.mp4"  # title = source_ref
    assert job.duration_s == 42.5
    assert probe_calls and probe_calls[0][0] == "ffprobe"
    # The uploaded file must stay byte-identical: no conversion, no rewrite.
    content = (data_dir / "jobs" / job_id / "raw" / "clip.mp4").read_bytes()
    assert content == b"fake-bytes"


def test_upload_probe_failure_is_best_effort(make_job, monkeypatch, data_dir):
    job_id = make_job(source_type=SourceType.UPLOAD, source_ref="clip.mp4")
    _write_media(job_id, data_dir, "clip.mp4")

    def fake_run(cmd, **kwargs):
        raise FileNotFoundError("ffprobe not installed")

    monkeypatch.setattr(download_mod.subprocess, "run", fake_run)
    stage_download(job_id, _cfg(job_id, data_dir), threading.Event())  # must not raise

    job = _row(job_id)
    assert job.platform == "local"
    assert job.duration_s is None


def test_upload_missing_file_raises_stable_code(make_job, monkeypatch, data_dir):
    job_id = make_job(source_type=SourceType.UPLOAD, source_ref="gone.mp4")
    with pytest.raises(UploadFileMissingError) as excinfo:
        stage_download(job_id, _cfg(job_id, data_dir), threading.Event())
    assert excinfo.value.code == "upload_file_missing"


def test_upload_missing_file_marks_failed_via_runner(make_job, monkeypatch, data_dir):
    # End-to-end through the stage runner: FAILED + the stable error code.
    job_id = make_job(source_type=SourceType.UPLOAD, source_ref="gone.mp4")
    runner.process_job(job_id)

    job = _row(job_id)
    assert job.status is JobStatus.FAILED
    assert job.error_code == "upload_file_missing"
    assert "gone.mp4" in job.error_detail


def test_missing_upload_file_is_not_path_traversal(make_job, monkeypatch, data_dir):
    # source_ref with a traversal attempt must not escape raw/ even if a row
    # somehow carried one (sanitize_filename guards at creation).
    job_id = make_job(source_type=SourceType.UPLOAD, source_ref="../../etc/passwd")
    with pytest.raises(UploadFileMissingError):
        stage_download(job_id, _cfg(job_id, data_dir), threading.Event())


def test_bilibili_video_format_requests_audio():
    """Regression pin (2026-12-31): the old video selector
    ``bv*[ext=mp4]/bestvideo+bestaudio/best`` matched VIDEO-ONLY formats in
    its first alternative and short-circuited the ``+bestaudio`` branch —
    B站 DASH downloads came back without an audio stream and transcription
    died at ffmpeg with a bare exit code (live proof: job 5d9be84e,
    BV1cg2SzkEmT). The corrected selector must request an explicit
    video+audio pair; a live retry of that job is the functional proof.
    """
    from pathlib import Path

    from engine.vendor.downloaders import bilibili_downloader

    src = Path(bilibili_downloader.__file__).read_text(encoding="utf-8")
    assert (
        "'format': 'bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best'"
        in src
    )
    # Match the real opts line only — the SITE-FORK comment quotes the old
    # selector as documentation, so a bare substring check would false-positive.
    assert "'format': 'bv*" not in src
