"""Transcribe stage tests (WP-4). The engine facade is monkeypatched: no
network, no model downloads. The DB is the per-test SQLite file from conftest.
"""
from __future__ import annotations

import json
import threading

import pytest

from backend.app import db as db_mod
from backend.app.models import Artifact, ArtifactKind, Job, JobStatus, SourceType
from backend.workers import runner
from backend.workers import transcribe as transcribe_mod
from backend.workers.config import build_job_config
from backend.workers.transcribe import stage_transcribe
from engine.download import DownloadResult
from engine.errors import EngineConfigError, EngineError
from engine.vendor.exceptions.task import TaskCancelledError
from engine.vendor.models.transcriber_model import TranscriptResult, TranscriptSegment


def _row(job_id: str) -> Job:
    with db_mod.SessionLocal() as s:
        job = s.get(Job, job_id)
        s.expunge(job)
        return job


def _artifacts(job_id: str) -> dict:
    with db_mod.SessionLocal() as s:
        rows = s.query(Artifact).filter(Artifact.job_id == job_id).all()
        return {r.kind: r for r in rows}


def _cfg(job_id: str, data_dir):
    return build_job_config(data_dir / "jobs" / job_id)


def _write_raw(job_id: str, data_dir, name: str = "media.mp4", content: bytes = b"m" * 64):
    raw = data_dir / "jobs" / job_id / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    path = raw / name
    path.write_bytes(content)
    return path


def _write_sidecar(job_id: str, data_dir, content: bytes = b'{"segments": []}') -> str:
    raw = data_dir / "jobs" / job_id / "raw"
    path = raw / "vid.subtitles.json"
    path.write_bytes(content)
    return str(path)


def _stub_engine(monkeypatch, *, result=None, error=None, seen=None):
    """Replace the engine facade; writes the three artifacts on success."""

    def fake_transcribe(cfg, source, cancel_event=None):
        if seen is not None:
            seen.append((cfg, source))
        if error is not None:
            raise error
        cfg.gen_dir.mkdir(parents=True, exist_ok=True)
        (cfg.gen_dir / "transcript.json").write_text(
            json.dumps(
                {
                    "language": "en",
                    "full_text": "hello world",
                    "segments": [{"start": 0.0, "end": 1.0, "text": "hello world"}],
                }
            ),
            encoding="utf-8",
        )
        (cfg.gen_dir / "transcript.srt").write_text("SRT-BYTES" * 4, encoding="utf-8")
        (cfg.gen_dir / "transcript.vtt").write_text("VTT-BYTES" * 4, encoding="utf-8")
        if result is not None:
            return result
        return TranscriptResult(
            language="en",
            full_text="hello world",
            segments=[TranscriptSegment(start=0.0, end=1.0, text="hello world")],
        )

    monkeypatch.setattr(transcribe_mod, "transcribe", fake_transcribe)


def _valid_transcript(cfg, segments=None) -> None:
    cfg.gen_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "language": "en",
        "full_text": "hi",
        "segments": segments
        if segments is not None
        else [{"start": 0.0, "end": 1.0, "text": "hi"}],
    }
    (cfg.gen_dir / "transcript.json").write_text(json.dumps(payload), encoding="utf-8")


def test_url_source_passes_download_result_with_sidecar(make_job, monkeypatch, data_dir):
    job_id = make_job()
    media = _write_raw(job_id, data_dir)
    sidecar = _write_sidecar(job_id, data_dir)
    seen: list[tuple] = []
    _stub_engine(
        monkeypatch,
        seen=seen,
        result=TranscriptResult(
            language="en",
            full_text="hi",
            segments=[TranscriptSegment(start=0.0, end=1.0, text="hi")],
            raw={"source": "platform_subtitles", "path": sidecar},
        ),
    )

    stage_transcribe(job_id, _cfg(job_id, data_dir), threading.Event())

    assert len(seen) == 1
    cfg, source = seen[0]
    assert isinstance(source, DownloadResult)
    assert source.file_path == str(media)
    assert source.subtitles_path == sidecar

    job = _row(job_id)
    assert "transcription complete" in job.status_message
    assert "source=subtitles" in job.status_message
    arts = _artifacts(job_id)
    assert set(arts) == {
        ArtifactKind.TRANSCRIPT_JSON,
        ArtifactKind.SRT,
        ArtifactKind.VTT,
    }
    gen = data_dir / "jobs" / job_id / "gen"
    for kind, name in (
        (ArtifactKind.TRANSCRIPT_JSON, "transcript.json"),
        (ArtifactKind.SRT, "transcript.srt"),
        (ArtifactKind.VTT, "transcript.vtt"),
    ):
        row = arts[kind]
        assert row.path == str((gen / name).resolve())  # absolute, inside job dir
        assert row.size_bytes == (gen / name).stat().st_size > 0
        assert row.mime.startswith("text/") or row.mime == "application/json"
    assert arts[ArtifactKind.TRANSCRIPT_JSON].meta["source"] == "subtitles"


def test_url_source_without_sidecar_falls_to_asr_label(
    make_job, monkeypatch, data_dir
):
    job_id = make_job()
    _write_raw(job_id, data_dir)
    seen: list[tuple] = []
    _stub_engine(monkeypatch, seen=seen)

    stage_transcribe(job_id, _cfg(job_id, data_dir), threading.Event())

    _cfgv, source = seen[0]
    assert isinstance(source, DownloadResult)
    assert source.subtitles_path is None
    job = _row(job_id)
    assert "source=asr" in job.status_message


def test_upload_source_passes_raw_file(make_job, monkeypatch, data_dir):
    job_id = make_job(source_type=SourceType.UPLOAD, source_ref="clip.mp4")
    raw_path = _write_raw(job_id, data_dir, "clip.mp4")
    seen: list[tuple] = []
    _stub_engine(monkeypatch, seen=seen)

    stage_transcribe(job_id, _cfg(job_id, data_dir), threading.Event())

    _cfgv, source = seen[0]
    assert source == raw_path  # the uploaded file itself, no sidecar lookup
    assert not isinstance(source, DownloadResult)
    assert "source=asr" in _row(job_id).status_message


def test_skip_when_valid_transcript_exists(make_job, monkeypatch, data_dir):
    job_id = make_job(status=JobStatus.DOWNLOADING)
    cfg = _cfg(job_id, data_dir)
    _valid_transcript(cfg)

    def boom(*args, **kwargs):
        raise AssertionError("engine must not run when transcript.json is valid")

    monkeypatch.setattr(transcribe_mod, "transcribe", boom)
    stage_transcribe(job_id, cfg, threading.Event())

    # Missing siblings regenerate deterministically from the cached segments.
    assert (cfg.gen_dir / "transcript.srt").is_file()
    assert (cfg.gen_dir / "transcript.vtt").is_file()
    arts = _artifacts(job_id)
    assert set(arts) == {
        ArtifactKind.TRANSCRIPT_JSON,
        ArtifactKind.SRT,
        ArtifactKind.VTT,
    }
    assert "transcription complete" in _row(job_id).status_message


def test_empty_segments_list_is_a_valid_done_transcript(
    make_job, monkeypatch, data_dir
):
    # VideoNote-MCP semantics: an empty segment list is a legitimate
    # transcription (silence/music-only), not missing output.
    job_id = make_job(status=JobStatus.DOWNLOADING)
    cfg = _cfg(job_id, data_dir)
    _valid_transcript(cfg, segments=[])

    def boom(*args, **kwargs):
        raise AssertionError("empty-but-valid transcript must count as done")

    monkeypatch.setattr(transcribe_mod, "transcribe", boom)
    stage_transcribe(job_id, cfg, threading.Event())

    assert "0 segments" in _row(job_id).status_message
    assert ArtifactKind.SRT in _artifacts(job_id)


@pytest.mark.parametrize("content", ["", "{not json", '{"language": "en"}', "[]"])
def test_corrupt_transcript_is_not_done_and_reruns(
    make_job, monkeypatch, data_dir, content
):
    job_id = make_job(status=JobStatus.DOWNLOADING)
    _write_raw(job_id, data_dir)
    cfg = _cfg(job_id, data_dir)
    cfg.gen_dir.mkdir(parents=True, exist_ok=True)
    (cfg.gen_dir / "transcript.json").write_text(content, encoding="utf-8")
    seen: list[tuple] = []
    _stub_engine(monkeypatch, seen=seen)

    stage_transcribe(job_id, cfg, threading.Event())

    assert len(seen) == 1  # re-ran the engine


def test_skip_path_does_not_clobber_richer_artifact_meta(
    make_job, monkeypatch, data_dir
):
    # Completed run recorded source=asr + language; a duplicate enqueue hits
    # the skip path and must not overwrite that metadata.
    job_id = make_job(status=JobStatus.DOWNLOADING)
    _write_raw(job_id, data_dir)
    cfg = _cfg(job_id, data_dir)
    seen: list[tuple] = []
    _stub_engine(
        monkeypatch,
        seen=seen,
        result=TranscriptResult(
            language="zh",
            full_text="你好",
            segments=[TranscriptSegment(start=0.0, end=1.0, text="你好")],
        ),
    )
    stage_transcribe(job_id, cfg, threading.Event())  # fresh run: source=asr
    meta_before = _artifacts(job_id)[ArtifactKind.TRANSCRIPT_JSON].meta
    assert meta_before == {"segments": 1, "language": "zh", "source": "asr"}

    stage_transcribe(job_id, cfg, threading.Event())  # skip path
    assert len(seen) == 1  # engine did not re-run
    assert (
        _artifacts(job_id)[ArtifactKind.TRANSCRIPT_JSON].meta == meta_before
    )


def test_engine_error_propagates_with_stable_code(make_job, monkeypatch, data_dir):
    job_id = make_job(status=JobStatus.DOWNLOADING)
    _write_raw(job_id, data_dir)
    _stub_engine(monkeypatch, error=EngineConfigError("cfg.groq missing"))

    runner.process_job(job_id)

    job = _row(job_id)
    assert job.status is JobStatus.FAILED
    assert job.error_code == "engine_config"


def test_cancelled_mid_engine_registers_no_artifacts(
    make_job, monkeypatch, data_dir
):
    job_id = make_job(status=JobStatus.DOWNLOADING)
    _write_raw(job_id, data_dir)

    def cancel_then_raise(cfg, source, cancel_event=None):
        cancel_event.set()
        raise TaskCancelledError("stopped mid-transcription")

    monkeypatch.setattr(transcribe_mod, "transcribe", cancel_then_raise)
    runner.process_job(job_id)  # must not raise: the runner stops quietly

    job = _row(job_id)
    assert job.status is JobStatus.TRANSCRIBING  # API owns CANCELLED
    assert job.error_code is None
    assert _artifacts(job_id) == {}


def test_missing_upload_file_raises_stable_code(make_job, monkeypatch, data_dir):
    job_id = make_job(source_type=SourceType.UPLOAD, source_ref="gone.mp4")
    from backend.workers.download import UploadFileMissingError

    with pytest.raises(UploadFileMissingError):
        stage_transcribe(job_id, _cfg(job_id, data_dir), threading.Event())


def test_url_job_without_media_fails_with_media_missing(
    make_job, monkeypatch, data_dir
):
    job_id = make_job(status=JobStatus.DOWNLOADING)  # no raw/ files at all
    with pytest.raises(EngineError) as excinfo:
        stage_transcribe(job_id, _cfg(job_id, data_dir), threading.Event())
    assert excinfo.value.code == "media_missing"


def test_cancelled_during_engine_run_registers_no_artifacts(
    make_job, monkeypatch, data_dir
):
    # Race: the API cancels while the engine is finishing. The terminal row
    # wins — no artifact registration, no status_message overwrite.
    job_id = make_job(status=JobStatus.DOWNLOADING)
    _write_raw(job_id, data_dir)

    def cancel_mid_engine(cfg, source, cancel_event=None):
        with db_mod.SessionLocal() as s:
            job = s.get(Job, job_id)
            job.set_status(JobStatus.CANCELLED, "Cancelled by user")
            s.commit()
        cfg.gen_dir.mkdir(parents=True, exist_ok=True)
        (cfg.gen_dir / "transcript.json").write_text(
            json.dumps({"language": "en", "full_text": "x", "segments": []}),
            encoding="utf-8",
        )
        return TranscriptResult(language="en", full_text="x", segments=[])

    monkeypatch.setattr(transcribe_mod, "transcribe", cancel_mid_engine)
    stage_transcribe(job_id, _cfg(job_id, data_dir), threading.Event())

    job = _row(job_id)
    assert job.status is JobStatus.CANCELLED
    assert job.status_message == "Cancelled by user"  # not overwritten
    assert _artifacts(job_id) == {}
