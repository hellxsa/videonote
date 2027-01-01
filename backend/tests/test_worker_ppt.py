"""PPT stage tests (WP-7). The LLM is ALWAYS stubbed: the engine facade
(``generate_slides``) is monkeypatched for stage tests; the real renderer
runs on tiny specs (fast, no network). No real LLM calls anywhere.

Coverage: stage order + final-stage rule now on ppt, happy-path artifacts
+ meta + message, idempotent full skip, render-only path (LLM stub
untouched), corrupt-deck detection, invalid slides.json regeneration,
note_missing, llm_not_configured, cancel quiet (pre-set + mid-run), the
terminal-status guard, and frames-meta passing.
"""
from __future__ import annotations

import json
import threading

import pytest

from backend.app import db as db_mod
from backend.app.config import settings
from backend.app.models import Artifact, ArtifactKind, Job, JobStatus
from backend.workers import ppt as ppt_mod
from backend.workers import runner
from backend.workers.config import build_job_config
from backend.workers.ppt import (
    PPTX_MIME,
    PPTX_NAME,
    SLIDES_JSON_MIME,
    SLIDES_JSON_NAME,
    stage_ppt,
)
from engine.config import JobConfig
from engine.errors import LLMNotConfiguredError, NoteMissingError
from engine.pptx_render import render_deck
from engine.slides import SlidesResult, SlidesSpec
from engine.vendor.exceptions.task import TaskCancelledError


@pytest.fixture(autouse=True)
def fake_llm_settings(monkeypatch):
    """A fake-but-configured LLM for every test in this file (conftest
    cleared the real VNS_LLM_* env)."""
    monkeypatch.setattr(settings, "llm_base_url", "http://fake-gateway/v1")
    monkeypatch.setattr(settings, "llm_api_key", "fake-key")
    monkeypatch.setattr(settings, "llm_model", "fake-model")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _row(job_id: str) -> Job:
    with db_mod.SessionLocal() as s:
        job = s.get(Job, job_id)
        s.expunge(job)
        return job


def _artifact(job_id: str, kind: ArtifactKind) -> Artifact | None:
    with db_mod.SessionLocal() as s:
        return s.query(Artifact).filter(
            Artifact.job_id == job_id, Artifact.kind == kind
        ).one_or_none()


def _cfg(job_id: str, data_dir) -> JobConfig:
    return build_job_config(data_dir / "jobs" / job_id)


def _gen_dir(job_id: str, data_dir):
    path = data_dir / "jobs" / job_id / "gen"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _spec(theme: str = "clean-dark") -> SlidesSpec:
    return SlidesSpec.model_validate(
        {
            "title": "测试视频",
            "theme": theme,
            "slides": [
                {"layout": "title", "title": "测试视频"},
                {"layout": "bullets", "title": "要点", "bullets": ["一", "二"]},
            ],
        }
    )


def _result(spec: SlidesSpec | None = None) -> SlidesResult:
    return SlidesResult(
        spec=spec or _spec(),
        raw_text="{}",
        attempts=1,
        prompt_tokens=100,
        completion_tokens=42,
        reasoning_tokens=30,
        total_tokens=142,
        llm_calls=1,
        wall_time_s=1.5,
    )


def _stub_generate(monkeypatch, result=None, *, error=None, capture=None):
    """Replace the engine facade; record calls; return the canned result."""

    def fake_generate_slides(cfg, note_path, frames_meta, cancel_event=None, *, title=""):
        if capture is not None:
            capture.append(
                {"cfg": cfg, "note_path": note_path, "frames_meta": frames_meta, "title": title}
            )
        if error is not None:
            raise error
        return result if result is not None else _result()

    monkeypatch.setattr(ppt_mod, "generate_slides", fake_generate_slides)


def _boom(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("the LLM must not run on this path")

    monkeypatch.setattr(ppt_mod, "generate_slides", boom)


def _write_note(job_id: str, data_dir, content: str = "# 测试笔记\n\n## 简介\nstub。\n"):
    gen = _gen_dir(job_id, data_dir)
    path = gen / "note.md"
    path.write_text(content, encoding="utf-8")
    return path


def _write_slides_json(job_id: str, data_dir, spec: SlidesSpec | None = None) -> None:
    gen = _gen_dir(job_id, data_dir)
    payload = (spec or _spec()).model_dump(mode="json", exclude_none=True)
    (gen / SLIDES_JSON_NAME).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _render_deck_file(job_id: str, data_dir, spec: SlidesSpec | None = None):
    gen = _gen_dir(job_id, data_dir)
    render_deck(spec or _spec(), gen, gen / PPTX_NAME)


def _frames_artifact_row(job_id: str, data_dir, count: int = 2) -> None:
    frames_dir = (_gen_dir(job_id, data_dir) / "frames").resolve()
    frames_dir.mkdir(parents=True, exist_ok=True)
    meta = {
        "frames": [
            str(frames_dir / "frame_01_05.jpg"),
            str(frames_dir / "frame_00_12.jpg"),
        ][:count],
        "count": count,
        "max_frames": 30,
    }
    with db_mod.SessionLocal() as s:
        s.add(
            Artifact(
                job_id=job_id,
                kind=ArtifactKind.FRAMES,
                path=str(frames_dir),
                mime="application/octet-stream",
                size_bytes=count * 100,
                meta=meta,
            )
        )
        s.commit()


# ---------------------------------------------------------------------------
# Stage order + runner selection + final-stage rule
# ---------------------------------------------------------------------------


def test_ppt_stage_appended_after_note_and_is_final():
    stages = [(s.name, s.from_status, s.to_status) for s in runner.STAGES]
    assert stages[-2] == ("note", JobStatus.ANALYZING_FRAMES, JobStatus.GENERATING_NOTE)
    assert stages[-1] == ("ppt", JobStatus.GENERATING_NOTE, JobStatus.GENERATING_PPT)


def test_runner_picks_ppt_for_generating_note_job(make_job, monkeypatch, data_dir):
    job_id = make_job(status=JobStatus.GENERATING_NOTE)
    _write_note(job_id, data_dir)
    _stub_generate(monkeypatch)

    runner.process_job(job_id)

    job = _row(job_id)
    assert job.status is JobStatus.DONE  # ppt is the final stage -> DONE rule
    assert job.status_message.startswith("deck generated")
    assert _artifact(job_id, ArtifactKind.SLIDES_JSON) is not None
    assert _artifact(job_id, ArtifactKind.PPTX) is not None


# ---------------------------------------------------------------------------
# Happy path: artifacts + meta + message (stage called directly)
# ---------------------------------------------------------------------------


def test_happy_path_registers_both_artifacts_and_message(make_job, monkeypatch, data_dir):
    job_id = make_job(status=JobStatus.GENERATING_NOTE)
    _write_note(job_id, data_dir)
    _stub_generate(monkeypatch)

    stage_ppt(job_id, _cfg(job_id, data_dir), threading.Event())

    gen = data_dir / "jobs" / job_id / "gen"
    assert (gen / SLIDES_JSON_NAME).is_file()
    assert (gen / PPTX_NAME).is_file() and (gen / PPTX_NAME).stat().st_size > 0

    slides_art = _artifact(job_id, ArtifactKind.SLIDES_JSON)
    assert slides_art is not None
    assert slides_art.mime == SLIDES_JSON_MIME
    assert slides_art.meta["slides"] == 2
    assert slides_art.meta["theme"] == "clean-dark"
    assert slides_art.meta["source"] == "llm"

    pptx_art = _artifact(job_id, ArtifactKind.PPTX)
    assert pptx_art is not None
    assert pptx_art.mime == PPTX_MIME
    # Cost baseline in the deck meta (WP-6 NOTE_MD precedent).
    assert pptx_art.meta["prompt_tokens"] == 100
    assert pptx_art.meta["completion_tokens"] == 42
    assert pptx_art.meta["reasoning_tokens"] == 30
    assert pptx_art.meta["total_tokens"] == 142
    assert pptx_art.meta["llm_calls"] == 1
    assert pptx_art.meta["model"] == "fake-model"
    assert pptx_art.meta["wall_time_s"] == 1.5
    assert pptx_art.meta["render_time_s"] >= 0.0

    job = _row(job_id)
    assert job.status_message == "deck generated (2 slides, theme clean-dark, 42 tokens)"


def test_stage_passes_frames_meta_and_title(make_job, monkeypatch, data_dir):
    job_id = make_job(status=JobStatus.GENERATING_NOTE, title="我的视频")
    _write_note(job_id, data_dir)
    _frames_artifact_row(job_id, data_dir)
    capture: list[dict] = []
    _stub_generate(monkeypatch, capture=capture)

    stage_ppt(job_id, _cfg(job_id, data_dir), threading.Event())

    assert len(capture) == 1
    assert capture[0]["frames_meta"]["count"] == 2
    assert capture[0]["title"] == "我的视频"


def test_stage_without_frames_artifact_passes_none(make_job, monkeypatch, data_dir):
    job_id = make_job(status=JobStatus.GENERATING_NOTE)
    _write_note(job_id, data_dir)
    capture: list[dict] = []
    _stub_generate(monkeypatch, capture=capture)

    stage_ppt(job_id, _cfg(job_id, data_dir), threading.Event())

    assert capture[0]["frames_meta"] is None


# ---------------------------------------------------------------------------
# Idempotency: full skip / render-only / corrupt deck / invalid slides.json
# ---------------------------------------------------------------------------


def test_idempotent_full_skip(make_job, monkeypatch, data_dir):
    job_id = make_job(status=JobStatus.GENERATING_NOTE)
    _write_note(job_id, data_dir)
    _write_slides_json(job_id, data_dir)
    _render_deck_file(job_id, data_dir)
    _boom(monkeypatch)  # neither the LLM nor a re-render may run

    stage_ppt(job_id, _cfg(job_id, data_dir), threading.Event())

    assert _artifact(job_id, ArtifactKind.SLIDES_JSON) is not None
    assert _artifact(job_id, ArtifactKind.PPTX) is not None
    assert _row(job_id).status_message.startswith("deck generated")


def test_skip_path_recreates_vanished_artifact_rows(make_job, monkeypatch, data_dir):
    # Crash window: files on disk, artifact rows gone. The skip path must
    # recreate them (the note stage's _finish_cached_note precedent).
    job_id = make_job(status=JobStatus.GENERATING_NOTE)
    _write_note(job_id, data_dir)
    _write_slides_json(job_id, data_dir)
    _render_deck_file(job_id, data_dir)
    _boom(monkeypatch)

    stage_ppt(job_id, _cfg(job_id, data_dir), threading.Event())

    assert _artifact(job_id, ArtifactKind.SLIDES_JSON) is not None
    assert _artifact(job_id, ArtifactKind.PPTX) is not None


def test_render_only_path_no_llm_call(make_job, monkeypatch, data_dir):
    job_id = make_job(status=JobStatus.GENERATING_NOTE)
    _write_note(job_id, data_dir)
    _write_slides_json(job_id, data_dir)
    # No deck.pptx on disk (the LLM output survived, the render did not).
    _boom(monkeypatch)

    stage_ppt(job_id, _cfg(job_id, data_dir), threading.Event())

    gen = data_dir / "jobs" / job_id / "gen"
    assert (gen / PPTX_NAME).is_file()
    from pptx import Presentation

    Presentation(str(gen / PPTX_NAME))  # a real, openable deck
    pptx_art = _artifact(job_id, ArtifactKind.PPTX)
    assert pptx_art.meta["source"] == "render_only"
    assert "completion_tokens" not in pptx_art.meta  # no LLM ran: honest unknown
    assert _row(job_id).status_message.startswith("deck generated")


def test_corrupt_deck_detected_and_rerendered(make_job, monkeypatch, data_dir):
    job_id = make_job(status=JobStatus.GENERATING_NOTE)
    _write_note(job_id, data_dir)
    _write_slides_json(job_id, data_dir)
    gen = _gen_dir(job_id, data_dir)
    (gen / PPTX_NAME).write_bytes(b"this is not a pptx package")
    _boom(monkeypatch)

    stage_ppt(job_id, _cfg(job_id, data_dir), threading.Event())

    from pptx import Presentation

    Presentation(str(gen / PPTX_NAME))  # replaced by a valid deck
    assert _artifact(job_id, ArtifactKind.PPTX) is not None


def test_invalid_slides_json_regenerates(make_job, monkeypatch, data_dir):
    # A crash-window leftover with a schema violation: treated as absent,
    # the full path regenerates it.
    job_id = make_job(status=JobStatus.GENERATING_NOTE)
    _write_note(job_id, data_dir)
    gen = _gen_dir(job_id, data_dir)
    (gen / SLIDES_JSON_NAME).write_text('{"theme": "nope", "slides": []}', encoding="utf-8")
    _stub_generate(monkeypatch)

    stage_ppt(job_id, _cfg(job_id, data_dir), threading.Event())

    payload = json.loads((gen / SLIDES_JSON_NAME).read_text(encoding="utf-8"))
    assert payload["theme"] == "clean-dark"
    assert len(payload["slides"]) == 2


# ---------------------------------------------------------------------------
# Failure paths: note_missing, llm_not_configured
# ---------------------------------------------------------------------------


def _no_provider(**kwargs):
    raise AssertionError("the LLM must not run for a missing note")


def test_note_missing_failure(make_job, monkeypatch, data_dir):
    # No note.md: the REAL facade fails with the stable code before any
    # LLM call (the provider construction is trapped as a safety net).
    from engine import slides as slides_mod

    monkeypatch.setattr(slides_mod, "OpenAICompatibleProvider", _no_provider)
    job_id = make_job(status=JobStatus.GENERATING_NOTE)

    with pytest.raises(NoteMissingError) as exc_info:
        stage_ppt(job_id, _cfg(job_id, data_dir), threading.Event())
    assert exc_info.value.code == "note_missing"
    assert _artifact(job_id, ArtifactKind.PPTX) is None


def test_note_missing_via_runner_marks_failed(make_job, monkeypatch, data_dir):
    from engine import slides as slides_mod

    monkeypatch.setattr(slides_mod, "OpenAICompatibleProvider", _no_provider)
    job_id = make_job(status=JobStatus.GENERATING_NOTE)
    # No note.md written; the real facade raises note_missing before the LLM.
    runner.process_job(job_id)

    job = _row(job_id)
    assert job.status is JobStatus.FAILED
    assert job.error_code == "note_missing"


def test_llm_not_configured(make_job, monkeypatch, data_dir):
    job_id = make_job(status=JobStatus.GENERATING_NOTE)
    _write_note(job_id, data_dir)
    monkeypatch.setattr(settings, "llm_base_url", "")
    with pytest.raises(LLMNotConfiguredError) as exc_info:
        stage_ppt(job_id, _cfg(job_id, data_dir), threading.Event())
    assert exc_info.value.code == "llm_not_configured"


# ---------------------------------------------------------------------------
# Cancellation + terminal guard
# ---------------------------------------------------------------------------


def test_cancel_before_stage_writes_nothing(make_job, data_dir):
    job_id = make_job(status=JobStatus.GENERATING_NOTE)
    _write_note(job_id, data_dir)
    event = threading.Event()
    event.set()
    with pytest.raises(TaskCancelledError):
        stage_ppt(job_id, _cfg(job_id, data_dir), event)
    gen = data_dir / "jobs" / job_id / "gen"
    assert not (gen / SLIDES_JSON_NAME).exists()
    assert not (gen / PPTX_NAME).exists()
    assert _artifact(job_id, ArtifactKind.PPTX) is None


def test_cancel_during_llm_run_writes_nothing(make_job, monkeypatch, data_dir):
    # Race: the API cancels while the LLM runs. The facade boundary check
    # must stop the stage: no files, no artifacts, terminal row untouched.
    job_id = make_job(status=JobStatus.GENERATING_NOTE)
    _write_note(job_id, data_dir)

    def cancel_mid_llm(cfg, note_path, frames_meta, cancel_event=None, *, title=""):
        cancel_event.set()
        with db_mod.SessionLocal() as s:
            job = s.get(Job, job_id)
            job.set_status(JobStatus.CANCELLED, "Cancelled by user")
            s.commit()
        return _result()

    monkeypatch.setattr(ppt_mod, "generate_slides", cancel_mid_llm)

    with pytest.raises(TaskCancelledError):
        stage_ppt(job_id, _cfg(job_id, data_dir), threading.Event())

    gen = data_dir / "jobs" / job_id / "gen"
    assert not (gen / SLIDES_JSON_NAME).exists()
    assert not (gen / PPTX_NAME).exists()
    assert _artifact(job_id, ArtifactKind.PPTX) is None
    job = _row(job_id)
    assert job.status is JobStatus.CANCELLED
    assert job.status_message == "Cancelled by user"


def test_terminal_during_render_registers_nothing(make_job, monkeypatch, data_dir):
    # The job reaches CANCELLED between the LLM run and the DB commit:
    # the terminal row wins; no artifacts, message not overwritten.
    job_id = make_job(status=JobStatus.GENERATING_NOTE)
    _write_note(job_id, data_dir)

    def cancel_after_llm(cfg, note_path, frames_meta, cancel_event=None, *, title=""):
        with db_mod.SessionLocal() as s:
            job = s.get(Job, job_id)
            job.set_status(JobStatus.CANCELLED, "Cancelled by user")
            s.commit()
        return _result()

    monkeypatch.setattr(ppt_mod, "generate_slides", cancel_after_llm)

    stage_ppt(job_id, _cfg(job_id, data_dir), threading.Event())

    assert _artifact(job_id, ArtifactKind.PPTX) is None
    assert _artifact(job_id, ArtifactKind.SLIDES_JSON) is None
    job = _row(job_id)
    assert job.status is JobStatus.CANCELLED
    assert job.status_message == "Cancelled by user"


# --- illustrated-note regression (2027-01-01, job 59412ebb) ------------------


def test_strip_embedded_images_collapses_data_uris():
    """Illustrated notes embed base64 keyframes; the slides call must
    never see the payloads (live: a 545k-token prompt overflowed the
    gateway's 512k context). Each image collapses to its alt label."""
    from engine.slides import _strip_embedded_images

    text = (
        "# 标题\n\n![封面](data:image/jpeg;base64,AAAA)\n\n## 简介\n内容\n\n"
        "**[00:32]**\n\n![关键帧 00:32](data:image/jpeg;base64,BBBB)\n"
    )
    out = _strip_embedded_images(text)
    assert "data:" not in out
    assert "base64" not in out
    assert "[封面]" in out
    assert "[关键帧 00:32]" in out
    # Non-image markdown is untouched.
    assert "# 标题" in out
    assert "## 简介\n内容" in out


def test_load_note_text_strips_illustrated_images(tmp_path):
    from engine.slides import _load_note_text

    note = tmp_path / "note.md"
    note.write_text(
        "# 笔记\n\n![封面](data:image/jpeg;base64,AAAA)\n\n## 简介\n内容\n",
        encoding="utf-8",
    )
    text = _load_note_text(note)
    assert "data:image" not in text
    assert "[封面]" in text
    assert "## 简介" in text
