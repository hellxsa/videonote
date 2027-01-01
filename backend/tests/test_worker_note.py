"""Note stage tests (WP-6). The LLM is ALWAYS stubbed: the engine facade
(``generate_note``) is monkeypatched for stage tests, and a fake OpenAI
client is injected for facade tests. No network, no real LLM calls.

Coverage: stage order, happy path artifact + message, idempotent skip,
empty/corrupt note.md re-runs, llm_not_configured, the reasoning-model
null-content retry (once, then llm_empty_content), frame timeline sections,
cancel-at-boundary quiet stop, the frames-crash handoff, the generic
final-stage -> DONE rule (both sides + skip-path self-heal + no-legal-edge
parking), and transcript error codes.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import threading
from types import SimpleNamespace

import pytest

from backend.app import db as db_mod
from backend.app.config import settings
from backend.app.models import Artifact, ArtifactKind, Job, JobStatus
from backend.workers import frames as frames_mod
from backend.workers import note as note_mod
from backend.workers import runner
from backend.workers.config import build_job_config
from backend.workers.note import NOTE_MD_MIME, NOTE_MD_NAME, stage_note
from engine import notes as notes_mod
from engine.config import JobConfig, LLMConfig
from engine.errors import EngineError, LLMEmptyContentError, LLMNotConfiguredError
from engine.notes import (
    DEFAULT_MAX_TOKENS,
    RETRY_MAX_TOKENS,
    NoteResult,
    generate_note,
)
from engine.vendor.exceptions.task import TaskCancelledError


@pytest.fixture(autouse=True)
def fake_llm_settings(monkeypatch):
    """A fake-but-configured LLM for every test in this file. conftest
    already cleared the real VNS_LLM_* env; tests that need "not configured"
    override these to "" themselves."""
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


def _write_transcript(job_id: str, data_dir, segments: list[dict] | None = None):
    """Write a valid gen/transcript.json; return its path."""
    gen = _gen_dir(job_id, data_dir)
    if segments is None:
        segments = [
            {"start": 0.0, "end": 5.0, "text": "大家好，今天讲向量检索。"},
            {"start": 5.0, "end": 12.0, "text": "第一步，把文本切成块。"},
        ]
    path = gen / "transcript.json"
    path.write_text(
        json.dumps({"language": "zh", "full_text": "", "segments": segments}),
        encoding="utf-8",
    )
    return path


def _write_frames_marker(job_id: str, data_dir) -> None:
    """The frames stage's completion signal (as if frames ran successfully)."""
    frames_dir = _gen_dir(job_id, data_dir) / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    (frames_dir / ".done").write_text("ok\n", encoding="utf-8")


def _write_note_md(job_id: str, data_dir, content: str):
    gen = _gen_dir(job_id, data_dir)
    path = gen / NOTE_MD_NAME
    path.write_text(content, encoding="utf-8")
    return path


def _stub_generate(monkeypatch, result=None, *, error=None, capture=None):
    """Replace the engine facade; record calls; return the canned result."""

    def fake_generate_note(
        cfg, transcript_path, frames_meta, cancel_event=None, *, title=""
    ):
        if capture is not None:
            capture.append(
                {
                    "cfg": cfg,
                    "transcript_path": transcript_path,
                    "frames_meta": frames_meta,
                    "title": title,
                }
            )
        if error is not None:
            raise error
        if result is not None:
            return result
        return NoteResult(
            markdown="# 测试笔记\n\n## 简介\nstub。\n",
            prompt_tokens=100,
            completion_tokens=42,
            reasoning_tokens=30,
            total_tokens=142,
            llm_calls=1,
            wall_time_s=1.5,
        )

    monkeypatch.setattr(note_mod, "generate_note", fake_generate_note)


def _frames_artifact_row(job_id: str, data_dir, count: int = 2) -> None:
    """Insert a FRAMES artifact row the way the frames stage would."""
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
# Fake OpenAI client for FACADE tests (no network, no real LLM).
# ---------------------------------------------------------------------------


class _FakeUsage:
    def __init__(self, prompt=10, completion=5, reasoning=2):
        self.prompt_tokens = prompt
        self.completion_tokens = completion
        self.total_tokens = prompt + completion
        self.completion_tokens_details = SimpleNamespace(reasoning_tokens=reasoning)


class _FakeResponse:
    def __init__(self, content, finish_reason="stop", usage=None):
        self.choices = [
            SimpleNamespace(
                message=SimpleNamespace(content=content, reasoning_content=None),
                finish_reason=finish_reason,
            )
        ]
        self.usage = usage if usage is not None else _FakeUsage()


class _FakeCompletions:
    """Pops one response per create() call; the LAST response repeats
    forever (single-response stubs answer every call)."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        item = (
            self._responses.pop(0)
            if len(self._responses) > 1
            else self._responses[0]
        )
        return item(kwargs) if callable(item) else item


class FakeOpenAIClient:
    def __init__(self, responses):
        self.chat = SimpleNamespace(completions=_FakeCompletions(responses))


def _stub_provider(monkeypatch, client: FakeOpenAIClient) -> FakeOpenAIClient:
    """Inject the fake client where engine.notes builds the real one."""

    class _StubProvider:
        def __init__(self, api_key, base_url, proxy_url=None):
            self._client = client

        @property
        def get_client(self):
            return self._client

    monkeypatch.setattr(notes_mod, "OpenAICompatibleProvider", _StubProvider)
    return client


def _llm_cfg(tmp_path, max_context_tokens: int = 131072, vision: bool = True) -> JobConfig:
    return JobConfig(
        job_dir=tmp_path,
        llm=LLMConfig(
            base_url="http://fake-gateway/v1", api_key="fake-key", model="fake-model",
            max_context_tokens=max_context_tokens, vision=vision,
        ),
    )


# ---------------------------------------------------------------------------
# Stage order + runner selection
# ---------------------------------------------------------------------------


def test_note_stage_appended_after_frames():
    # WP-7: ppt is appended after note — note is no longer the final stage.
    stages = [(s.name, s.from_status, s.to_status) for s in runner.STAGES]
    assert stages[-3] == (
        "frames",
        JobStatus.TRANSCRIBING,
        JobStatus.ANALYZING_FRAMES,
    )
    assert stages[-2] == (
        "note",
        JobStatus.ANALYZING_FRAMES,
        JobStatus.GENERATING_NOTE,
    )
    assert stages[-1] == (
        "ppt",
        JobStatus.GENERATING_NOTE,
        JobStatus.GENERATING_PPT,
    )


def test_runner_picks_note_for_analyzing_frames_job(make_job, monkeypatch, data_dir):
    job_id = make_job(status=JobStatus.ANALYZING_FRAMES)
    _write_frames_marker(job_id, data_dir)
    _write_transcript(job_id, data_dir)
    capture: list[dict] = []
    _stub_generate(monkeypatch, capture=capture)

    runner.process_job(job_id)

    assert len(capture) == 1
    assert capture[0]["cfg"].job_dir == data_dir / "jobs" / job_id
    # WP-7: note is no longer the final stage — the job PARKS at
    # GENERATING_NOTE for the ppt stage instead of reaching DONE.
    assert _row(job_id).status is JobStatus.GENERATING_NOTE
    assert _row(job_id).status_message.startswith("note generated")


# ---------------------------------------------------------------------------
# Happy path: artifact + message (stage called directly)
# ---------------------------------------------------------------------------


def test_happy_path_registers_artifact_and_message(make_job, monkeypatch, data_dir):
    job_id = make_job(status=JobStatus.ANALYZING_FRAMES)
    _write_frames_marker(job_id, data_dir)
    _write_transcript(job_id, data_dir)
    result = NoteResult(
        markdown="# 测试笔记\n\n## 简介\nstub。\n",
        prompt_tokens=100,
        completion_tokens=42,
        reasoning_tokens=30,
        total_tokens=142,
        llm_calls=1,
        wall_time_s=1.5,
    )
    capture: list[dict] = []
    _stub_generate(monkeypatch, result=result, capture=capture)

    stage_note(job_id, _cfg(job_id, data_dir), threading.Event())

    note_path = (data_dir / "jobs" / job_id / "gen" / NOTE_MD_NAME).resolve()
    assert note_path.is_file()
    assert note_path.read_text(encoding="utf-8") == result.markdown
    art = _artifact(job_id, ArtifactKind.NOTE_MD)
    assert art is not None
    assert art.path == str(note_path)  # absolute, inside the job dir
    assert art.mime == NOTE_MD_MIME
    assert art.size_bytes == note_path.stat().st_size
    assert art.meta["chars"] == len(result.markdown)
    assert art.meta["completion_tokens"] == 42
    assert art.meta["reasoning_tokens"] == 30
    assert art.meta["llm_calls"] == 1
    assert art.meta["model"] == "fake-model"
    # The transcript + frames meta travel to the facade.
    assert capture[0]["transcript_path"].name == "transcript.json"
    assert capture[0]["frames_meta"] is None
    job = _row(job_id)
    assert job.status_message == (
        f"note generated ({len(result.markdown)} chars, 42 tokens)"
    )


def test_completion_message_without_usage(make_job, monkeypatch, data_dir):
    job_id = make_job(status=JobStatus.ANALYZING_FRAMES)
    _write_frames_marker(job_id, data_dir)
    _write_transcript(job_id, data_dir)
    _stub_generate(
        monkeypatch,
        NoteResult(markdown="# x\n", llm_calls=1),  # gateway reported no usage
    )

    stage_note(job_id, _cfg(job_id, data_dir), threading.Event())

    assert _row(job_id).status_message == "note generated (4 chars)"
    art = _artifact(job_id, ArtifactKind.NOTE_MD)
    assert "completion_tokens" not in art.meta


# ---------------------------------------------------------------------------
# Idempotency: the note.md done-marker
# ---------------------------------------------------------------------------


def test_idempotent_skip_without_llm(make_job, monkeypatch, data_dir):
    job_id = make_job(status=JobStatus.ANALYZING_FRAMES)
    _write_frames_marker(job_id, data_dir)
    _write_transcript(job_id, data_dir)
    _write_note_md(job_id, data_dir, "# 已生成的笔记\n内容若干。\n")

    def boom(*args, **kwargs):
        raise AssertionError("the LLM must not run when note.md exists")

    monkeypatch.setattr(note_mod, "generate_note", boom)

    stage_note(job_id, _cfg(job_id, data_dir), threading.Event())

    art = _artifact(job_id, ArtifactKind.NOTE_MD)
    assert art is not None
    assert art.meta["source"] == "cached"  # row recreated from disk
    assert _row(job_id).status_message.startswith("note generated")


def test_skip_path_preserves_rich_meta_and_message(make_job, monkeypatch, data_dir):
    job_id = make_job(status=JobStatus.ANALYZING_FRAMES)
    _write_frames_marker(job_id, data_dir)
    _write_transcript(job_id, data_dir)
    _write_note_md(job_id, data_dir, "# 笔记\n")
    # A completed run already recorded its stats; a crash-window resume must
    # not clobber them.
    with db_mod.SessionLocal() as s:
        s.add(
            Artifact(
                job_id=job_id,
                kind=ArtifactKind.NOTE_MD,
                path=str(
                    (data_dir / "jobs" / job_id / "gen" / NOTE_MD_NAME).resolve()
                ),
                mime=NOTE_MD_MIME,
                size_bytes=5,
                meta={"chars": 4, "completion_tokens": 99, "llm_calls": 2},
            )
        )
        job = s.get(Job, job_id)
        job.status_message = "note generated (4 chars, 99 tokens)"
        s.commit()

    def boom(*args, **kwargs):
        raise AssertionError("the LLM must not run on the skip path")

    monkeypatch.setattr(note_mod, "generate_note", boom)

    stage_note(job_id, _cfg(job_id, data_dir), threading.Event())

    art = _artifact(job_id, ArtifactKind.NOTE_MD)
    assert art.meta["completion_tokens"] == 99
    assert _row(job_id).status_message == "note generated (4 chars, 99 tokens)"


@pytest.mark.parametrize("content", ["", "   \n\t ", "\n\n"])
def test_empty_or_corrupt_note_md_reruns_the_llm(
    make_job, monkeypatch, data_dir, content
):
    job_id = make_job(status=JobStatus.ANALYZING_FRAMES)
    _write_frames_marker(job_id, data_dir)
    _write_transcript(job_id, data_dir)
    _write_note_md(job_id, data_dir, content)
    capture: list[dict] = []
    _stub_generate(monkeypatch, capture=capture)

    stage_note(job_id, _cfg(job_id, data_dir), threading.Event())

    assert len(capture) == 1  # empty/whitespace note.md is NOT done
    assert _artifact(job_id, ArtifactKind.NOTE_MD) is not None


# ---------------------------------------------------------------------------
# LLM configuration failures (stable codes, not crashes)
# ---------------------------------------------------------------------------


def test_llm_not_configured_raises_stable_code(make_job, monkeypatch, data_dir):
    monkeypatch.setattr(settings, "llm_base_url", "")
    monkeypatch.setattr(settings, "llm_api_key", "")
    job_id = make_job(status=JobStatus.ANALYZING_FRAMES)
    _write_frames_marker(job_id, data_dir)
    _write_transcript(job_id, data_dir)

    cfg = _cfg(job_id, data_dir)
    assert cfg.llm is None
    with pytest.raises(LLMNotConfiguredError) as excinfo:
        stage_note(job_id, cfg, threading.Event())
    assert excinfo.value.code == "llm_not_configured"
    assert not (data_dir / "jobs" / job_id / "gen" / NOTE_MD_NAME).exists()


def test_llm_not_configured_marks_failed_via_runner(make_job, monkeypatch, data_dir):
    monkeypatch.setattr(settings, "llm_base_url", "")
    monkeypatch.setattr(settings, "llm_api_key", "")
    job_id = make_job(status=JobStatus.ANALYZING_FRAMES)
    _write_frames_marker(job_id, data_dir)
    _write_transcript(job_id, data_dir)

    runner.process_job(job_id)

    job = _row(job_id)
    assert job.status is JobStatus.FAILED
    assert job.error_code == "llm_not_configured"
    assert _artifact(job_id, ArtifactKind.NOTE_MD) is None


def test_llm_empty_content_marks_failed_via_runner(make_job, monkeypatch, data_dir):
    job_id = make_job(status=JobStatus.ANALYZING_FRAMES)
    _write_frames_marker(job_id, data_dir)
    _write_transcript(job_id, data_dir)
    _stub_generate(
        monkeypatch, error=LLMEmptyContentError("模型连续返回空 content")
    )

    runner.process_job(job_id)

    job = _row(job_id)
    assert job.status is JobStatus.FAILED
    assert job.error_code == "llm_empty_content"
    assert not (data_dir / "jobs" / job_id / "gen" / NOTE_MD_NAME).exists()


def test_transcript_errors_have_stable_codes(make_job, data_dir):
    job_id = make_job(status=JobStatus.ANALYZING_FRAMES)
    _write_frames_marker(job_id, data_dir)
    cfg = _cfg(job_id, data_dir)  # fake llm configured by the autouse fixture

    # Empty segments -> transcript_empty.
    transcript_path = _write_transcript(job_id, data_dir, segments=[])
    with pytest.raises(EngineError) as excinfo:
        generate_note(cfg, transcript_path, None, threading.Event())
    assert excinfo.value.code == "transcript_empty"

    # Missing file -> transcript_missing.
    missing = cfg.gen_dir / "nope.json"
    with pytest.raises(EngineError) as excinfo:
        generate_note(cfg, missing, None, threading.Event())
    assert excinfo.value.code == "transcript_missing"

    # Corrupt JSON -> transcript_invalid.
    corrupt = cfg.gen_dir / "transcript.json"
    corrupt.write_text("{not json", encoding="utf-8")
    with pytest.raises(EngineError) as excinfo:
        generate_note(cfg, corrupt, None, threading.Event())
    assert excinfo.value.code == "transcript_invalid"


def test_facade_llm_not_configured(tmp_path):
    cfg = JobConfig(job_dir=tmp_path)  # llm=None
    transcript = _write_transcript("facade", tmp_path)
    with pytest.raises(LLMNotConfiguredError) as excinfo:
        generate_note(cfg, transcript, None, threading.Event())
    assert excinfo.value.code == "llm_not_configured"


# ---------------------------------------------------------------------------
# Frame timeline: meta -> prompt context + guaranteed section
# ---------------------------------------------------------------------------


def test_facade_frames_meta_timeline_section(tmp_path, monkeypatch):
    transcript = _write_transcript("timeline", tmp_path)
    frames_meta = {
        "frames": [
            str(tmp_path / "gen" / "frames" / "frame_01_05.jpg"),
            str(tmp_path / "gen" / "frames" / "frame_00_12.jpg"),
        ],
        "count": 2,
    }
    client = _stub_provider(
        monkeypatch,
        FakeOpenAIClient([_FakeResponse("# 笔记\n## 简介\n正文")]),
    )

    result = generate_note(
        _llm_cfg(tmp_path), transcript, frames_meta, threading.Event()
    )

    # Timeline section appended deterministically (model skipped it), sorted.
    assert "## 关键帧时间线" in result.markdown
    assert "- [00:12]" in result.markdown
    assert "- [01:05]" in result.markdown
    assert "共 2 张关键帧" in result.markdown
    # The frame timestamps also went into the prompt as TEXT context.
    prompt = client.chat.completions.calls[0]["messages"][0]["content"]
    assert "[00:12]" in prompt and "[01:05]" in prompt


def test_facade_prompt_is_teaching_contract(tmp_path, monkeypatch):
    """2027-01-01 operator prompt: the teaching-expert contract (knowledge
    points, tables) + pipeline glue (title, constraints). The dict-
    comprehension example must render with SINGLE braces — the template's
    double braces are .format() escapes."""
    transcript = _write_transcript("teach", tmp_path)
    client = _stub_provider(
        monkeypatch, FakeOpenAIClient([_FakeResponse("# 笔记\n正文")])
    )
    generate_note(_llm_cfg(tmp_path), transcript, None, threading.Event())
    content = client.chat.completions.calls[0]["messages"][0]["content"]
    text = (
        content
        if isinstance(content, str)
        else "\n".join(
            b.get("text", "") for b in content if b.get("type") == "text"
        )
    )
    assert "教学专家" in text
    assert "知识点提取" in text
    assert "表格展示" in text
    assert "{x: x**2 for x in range(5)}" in text
    assert "{{" not in text  # no unescaped double braces leaked


def test_facade_model_timeline_kept_when_present(tmp_path, monkeypatch):
    transcript = _write_transcript("timeline2", tmp_path)
    frames_meta = {
        "frames": [str(tmp_path / "gen" / "frames" / "frame_00_12.jpg")],
        "count": 1,
    }
    _stub_provider(
        monkeypatch,
        FakeOpenAIClient(
            [
                _FakeResponse(
                    "# 笔记\n## 关键帧时间线\n- [00:12]\n"
                    "## 金句引用\n> 「x」 —— [00:00]"
                )
            ]
        ),
    )

    result = generate_note(
        _llm_cfg(tmp_path), transcript, frames_meta, threading.Event()
    )

    assert result.markdown.count("关键帧时间线") == 1  # not duplicated
    assert "共 1 张关键帧" not in result.markdown  # model's version stands


def test_facade_no_frames_says_none(tmp_path, monkeypatch):
    transcript = _write_transcript("noframes", tmp_path)
    _stub_provider(
        monkeypatch, FakeOpenAIClient([_FakeResponse("# 笔记\n## 简介\n正文")])
    )

    result = generate_note(
        _llm_cfg(tmp_path), transcript, None, threading.Event()
    )

    assert "## 关键帧时间线" in result.markdown
    assert "无（纯音频内容，未提取关键帧）" in result.markdown


def test_stage_passes_frames_meta_from_artifact(make_job, monkeypatch, data_dir):
    job_id = make_job(status=JobStatus.ANALYZING_FRAMES)
    _write_frames_marker(job_id, data_dir)
    _write_transcript(job_id, data_dir)
    _frames_artifact_row(job_id, data_dir)
    capture: list[dict] = []
    _stub_generate(monkeypatch, capture=capture)

    stage_note(job_id, _cfg(job_id, data_dir), threading.Event())

    frames_meta = capture[0]["frames_meta"]
    assert frames_meta is not None
    assert frames_meta["count"] == 2
    assert len(frames_meta["frames"]) == 2


def test_stage_without_frames_artifact_passes_none(make_job, monkeypatch, data_dir):
    job_id = make_job(status=JobStatus.ANALYZING_FRAMES)
    _write_frames_marker(job_id, data_dir)
    _write_transcript(job_id, data_dir)
    capture: list[dict] = []
    _stub_generate(monkeypatch, capture=capture)

    stage_note(job_id, _cfg(job_id, data_dir), threading.Event())

    assert capture[0]["frames_meta"] is None


# ---------------------------------------------------------------------------
# Reasoning-model null-content handling (facade, fake client)
# ---------------------------------------------------------------------------


def test_null_content_retries_once_with_larger_budget(tmp_path, monkeypatch):
    transcript = _write_transcript("retry", tmp_path)
    null_response = _FakeResponse(
        None,
        finish_reason="length",
        usage=_FakeUsage(prompt=100, completion=8000, reasoning=8000),
    )
    real_response = _FakeResponse(
        "# 标题\n## 简介\n真实内容",
        finish_reason="stop",
        usage=_FakeUsage(prompt=120, completion=300, reasoning=100),
    )
    client = _stub_provider(
        monkeypatch, FakeOpenAIClient([null_response, real_response])
    )

    result = generate_note(
        _llm_cfg(tmp_path), transcript, None, threading.Event()
    )

    assert result.markdown.startswith("# 标题")
    assert result.llm_calls == 2
    budgets = [c["max_tokens"] for c in client.chat.completions.calls]
    assert budgets == [DEFAULT_MAX_TOKENS, RETRY_MAX_TOKENS]
    # Usage accumulates across BOTH calls (the wasted budget is real spend).
    assert result.completion_tokens == 8300
    assert result.reasoning_tokens == 8100
    assert result.prompt_tokens == 220


def test_null_content_retry_then_fail_is_stable(tmp_path, monkeypatch):
    transcript = _write_transcript("retryfail", tmp_path)
    null_response = _FakeResponse(None, finish_reason="length")
    client = _stub_provider(monkeypatch, FakeOpenAIClient([null_response]))

    with pytest.raises(LLMEmptyContentError) as excinfo:
        generate_note(_llm_cfg(tmp_path), transcript, None, threading.Event())

    assert excinfo.value.code == "llm_empty_content"
    assert len(client.chat.completions.calls) == 2  # exactly one retry


def test_long_transcript_chunks_and_merges(tmp_path, monkeypatch):
    # Two oversized segments force two chunks; the vendored merge loop then
    # combines the partials. Exercises the facade's merge-prompt override
    # (the live corpus transcripts all fit one chunk) and the outline
    # injection for chunk 2.
    #
    # A small context window (32768) keeps the derived chunk budget at the
    # 12000 floor, so these ~18k-char segments split into two chunks; the
    # 128k default (98304 budget) would fit them in one call.
    transcript = _write_transcript(
        "merge",
        tmp_path,
        segments=[
            {"start": 0.0, "end": 60.0, "text": "字" * 9000},
            {"start": 60.0, "end": 120.0, "text": "词" * 9000},
        ],
    )
    chunk1 = _FakeResponse("# 章节一\n## 简介\n第一段内容")
    chunk2 = _FakeResponse("## 简介续\n第二段内容")
    merged = _FakeResponse("# 合并后的笔记\n## 简介\n完整内容")
    client = _stub_provider(
        monkeypatch, FakeOpenAIClient([chunk1, chunk2, merged])
    )

    result = generate_note(
        _llm_cfg(tmp_path, max_context_tokens=32768), transcript, None, threading.Event()
    )

    calls = client.chat.completions.calls
    assert len(calls) == 3  # two chunk calls + one merge call
    # Chunk calls carry the teaching-expert note prompt (2027-01-01);
    # chunk 2 gets the outline of chunk 1's headings injected (vendored
    # outline semantics).
    assert "教学专家" in calls[0]["messages"][0]["content"]
    assert "已生成的章节大纲" in calls[1]["messages"][0]["content"]
    # The merge call carries the facade's merge prompt (not the vendored one).
    assert calls[2]["messages"][0]["content"].startswith(notes_mod._MERGE_PROMPT)
    # Final markdown is the merged answer (+ the guaranteed timeline section).
    assert result.markdown.startswith("# 合并后的笔记")
    assert "## 关键帧时间线" in result.markdown
    assert result.llm_calls == 3


def test_response_without_choices_is_not_success(tmp_path, monkeypatch):
    # A response with no choices at all is also "no usable content".
    transcript = _write_transcript("nochoices", tmp_path)
    empty_response = _FakeResponse("ignored")
    empty_response.choices = []
    _stub_provider(monkeypatch, FakeOpenAIClient([empty_response]))

    with pytest.raises(LLMEmptyContentError):
        generate_note(_llm_cfg(tmp_path), transcript, None, threading.Event())


# ---------------------------------------------------------------------------
# Cancellation: quiet, at boundaries, no artifacts
# ---------------------------------------------------------------------------


def test_cancel_before_stage_writes_nothing(make_job, monkeypatch, data_dir):
    job_id = make_job(status=JobStatus.ANALYZING_FRAMES)
    _write_frames_marker(job_id, data_dir)
    _write_transcript(job_id, data_dir)
    capture: list[dict] = []
    _stub_generate(monkeypatch, capture=capture)

    event = threading.Event()
    event.set()
    with pytest.raises(TaskCancelledError):
        stage_note(job_id, _cfg(job_id, data_dir), event)

    assert capture == []  # the facade never ran
    assert not (data_dir / "jobs" / job_id / "gen" / NOTE_MD_NAME).exists()
    assert _artifact(job_id, ArtifactKind.NOTE_MD) is None


def test_facade_cancel_at_chunk_boundary(tmp_path, monkeypatch):
    # Two oversized segments force two chunks; the fake sets cancel_event
    # during the FIRST completion. The vendored chunk loop checks cancel at
    # every boundary: the second call must never happen. Boundary-only
    # cancellation is the documented contract (an in-flight completion
    # cannot be interrupted — sync OpenAI client).
    transcript = _write_transcript(
        "cancel",
        tmp_path,
        segments=[
            {"start": 0.0, "end": 60.0, "text": "字" * 9000},
            {"start": 60.0, "end": 120.0, "text": "词" * 9000},
        ],
    )
    event = threading.Event()

    def first_call(kwargs):
        event.set()  # the API cancelled while chunk 1 was in flight
        return _FakeResponse("第一段笔记")

    client = _stub_provider(monkeypatch, FakeOpenAIClient([first_call]))

    with pytest.raises(TaskCancelledError):
        generate_note(_llm_cfg(tmp_path), transcript, None, event)

    assert len(client.chat.completions.calls) == 1  # stopped at the boundary


def test_terminal_during_llm_run_registers_nothing(make_job, monkeypatch, data_dir):
    # Race: the API cancels while the LLM runs. The terminal row wins: no
    # note.md, no artifact, message not overwritten.
    job_id = make_job(status=JobStatus.ANALYZING_FRAMES)
    _write_frames_marker(job_id, data_dir)
    _write_transcript(job_id, data_dir)

    def cancel_mid_llm(
        cfg, transcript_path, frames_meta, cancel_event=None, *, title=""
    ):
        with db_mod.SessionLocal() as s:
            job = s.get(Job, job_id)
            job.set_status(JobStatus.CANCELLED, "Cancelled by user")
            s.commit()
        return NoteResult(markdown="# 不该落盘的笔记\n", completion_tokens=5)

    monkeypatch.setattr(note_mod, "generate_note", cancel_mid_llm)

    stage_note(job_id, _cfg(job_id, data_dir), threading.Event())

    job = _row(job_id)
    assert job.status is JobStatus.CANCELLED
    assert job.status_message == "Cancelled by user"
    assert not (data_dir / "jobs" / job_id / "gen" / NOTE_MD_NAME).exists()
    assert _artifact(job_id, ArtifactKind.NOTE_MD) is None


# ---------------------------------------------------------------------------
# Frames-crash handoff: ANALYZING_FRAMES without the frames done-marker
# ---------------------------------------------------------------------------


def test_frames_crash_handoff_completes_frames_then_note(
    make_job, monkeypatch, data_dir
):
    job_id = make_job(status=JobStatus.ANALYZING_FRAMES)
    _write_transcript(job_id, data_dir)
    raw = data_dir / "jobs" / job_id / "raw"
    raw.mkdir(parents=True)
    (raw / "media.mp4").write_bytes(b"media-bytes" * 16)
    # NO frames done-marker: the frames stage crashed mid-extraction.

    def fake_extract(cfg, media_path, cancel_event=None):
        frames_dir = cfg.gen_dir / "frames"
        frames_dir.mkdir(parents=True, exist_ok=True)
        frame = frames_dir / "frame_00_03.jpg"
        frame.write_bytes(b"jpg-bytes")
        return [frame]

    monkeypatch.setattr(frames_mod, "extract", fake_extract)
    capture: list[dict] = []
    _stub_generate(monkeypatch, capture=capture)

    runner.process_job(job_id)

    # Frames completed first (artifact + marker), then the note ran with the
    # frames meta, and the job reached DONE.
    frames_art = _artifact(job_id, ArtifactKind.FRAMES)
    assert frames_art is not None
    assert frames_art.meta["count"] == 1
    assert (data_dir / "jobs" / job_id / "gen" / "frames" / ".done").is_file()
    assert len(capture) == 1
    assert capture[0]["frames_meta"]["count"] == 1
    # WP-7: the handoff completes frames + note, then the job parks at
    # GENERATING_NOTE for the ppt stage (note is no longer final).
    assert _row(job_id).status is JobStatus.GENERATING_NOTE
    assert _row(job_id).status_message.startswith("note generated")


# ---------------------------------------------------------------------------
# Generic final-stage -> DONE rule (WP-6, lead-approved)
# ---------------------------------------------------------------------------


def test_final_stage_completion_reaches_done(make_job, monkeypatch, data_dir):
    # Pin STAGES to the WP-6 era (note last): a completed note run reaches
    # DONE. With the real (WP-7) STAGES the job parks at GENERATING_NOTE —
    # covered by test_later_stage_in_stages_keeps_job_at_generating_note and
    # the ppt stage's own tests.
    monkeypatch.setattr(runner, "STAGES", runner.STAGES[:4])
    job_id = make_job(status=JobStatus.ANALYZING_FRAMES)
    _write_frames_marker(job_id, data_dir)
    _write_transcript(job_id, data_dir)
    _stub_generate(monkeypatch)

    runner.process_job(job_id)

    job = _row(job_id)
    assert job.status is JobStatus.DONE
    assert job.status_message.startswith("note generated")


def test_later_stage_in_stages_keeps_job_at_generating_note(
    make_job, monkeypatch, data_dir
):
    # Simulated WP-7: a ppt stage appended after note moves the final-stage
    # rule forward — the job must PARK at GENERATING_NOTE instead.
    def fake_ppt(jid, cfg, cancel_event):
        raise AssertionError("the ppt stage must not run in this test")

    monkeypatch.setattr(
        runner,
        "STAGES",
        runner.STAGES
        + (
            runner.Stage(
                "ppt",
                JobStatus.GENERATING_NOTE,
                JobStatus.GENERATING_PPT,
                fake_ppt,
            ),
        ),
    )
    job_id = make_job(status=JobStatus.ANALYZING_FRAMES)
    _write_frames_marker(job_id, data_dir)
    _write_transcript(job_id, data_dir)
    _stub_generate(monkeypatch)

    runner.process_job(job_id)

    job = _row(job_id)
    assert job.status is JobStatus.GENERATING_NOTE  # parked for the ppt stage
    assert job.status_message.startswith("note generated")


def test_skip_path_self_heals_to_done(make_job, monkeypatch, data_dir):
    # A job parked at GENERATING_NOTE by a pre-rule run (note.md already on
    # disk): resume match -> idempotent skip -> final-stage rule -> DONE.
    # Pin STAGES to the WP-6 era (note last) so the NOTE skip path is the
    # one under test; with the real (WP-7) STAGES a GENERATING_NOTE job
    # fresh-starts the ppt stage instead.
    monkeypatch.setattr(runner, "STAGES", runner.STAGES[:4])
    job_id = make_job(status=JobStatus.GENERATING_NOTE)
    _write_frames_marker(job_id, data_dir)
    _write_transcript(job_id, data_dir)
    _write_note_md(job_id, data_dir, "# 旧笔记\n")

    def boom(*args, **kwargs):
        raise AssertionError("the LLM must not run on the skip path")

    monkeypatch.setattr(note_mod, "generate_note", boom)

    runner.process_job(job_id)

    job = _row(job_id)
    assert job.status is JobStatus.DONE
    assert _artifact(job_id, ArtifactKind.NOTE_MD) is not None


def test_final_stage_without_legal_done_edge_parks(make_job, monkeypatch, data_dir):
    # Pin STAGES to the frames era (frames last): ANALYZING_FRAMES -> DONE is
    # NOT a legal edge, so the state machine wins and the job parks.
    from backend.workers.download import stage_download
    from backend.workers.transcribe import stage_transcribe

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
    job_id = make_job(status=JobStatus.TRANSCRIBING)
    raw = data_dir / "jobs" / job_id / "raw"
    raw.mkdir(parents=True)
    (raw / "media.mp4").write_bytes(b"media-bytes" * 16)

    def fake_extract(cfg, media_path, cancel_event=None):
        return []  # zero-frame completion (audio-only-like)

    monkeypatch.setattr(frames_mod, "extract", fake_extract)

    runner.process_job(job_id)

    job = _row(job_id)
    assert job.status is JobStatus.ANALYZING_FRAMES  # parked, not DONE


# --- illustrated notes (2027-01-01: 图文, not 纯文字) ------------------------

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg not installed"
)


def _make_frame_jpg(path, color: str = "blue") -> None:
    """Tiny real JPEG via ffmpeg (the frames stage's output shape)."""
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", f"color=c={color}:s=320x240:d=1",
         "-frames:v", "1", str(path)],
        check=True, capture_output=True, timeout=60,
    )


@needs_ffmpeg
def test_illustrated_note_embeds_frames_as_data_uris(tmp_path, monkeypatch):
    """Real frames -> self-contained note: cover after the H1 + gallery at
    the end, images as base64 data URIs (render anywhere, export intact)."""
    frames_dir = tmp_path / "frames"
    frames_dir.mkdir()
    p1 = frames_dir / "frame_00_00.jpg"
    p2 = frames_dir / "frame_00_06.jpg"
    _make_frame_jpg(p1, "blue")
    _make_frame_jpg(p2, "red")
    transcript = _write_transcript("illus", tmp_path)
    _stub_provider(
        monkeypatch,
        FakeOpenAIClient([_FakeResponse("# 笔记\n\n## 简介\n内容")]),
    )

    result = generate_note(
        _llm_cfg(tmp_path),
        transcript,
        {"frames": [str(p1), str(p2)], "count": 2},
        threading.Event(),
    )

    md = result.markdown
    assert "data:image/jpeg;base64," in md
    assert "## 关键帧图集" in md
    assert "![封面]" in md
    assert "**[00:00]**" in md and "**[00:06]**" in md
    # The cover sits right after the H1 title line.
    lines = md.split("\n")
    h1 = next(i for i, line in enumerate(lines) if line.startswith("# "))
    assert "![封面]" in lines[h1 + 1] or "![封面]" in lines[h1 + 2]


def test_illustrated_note_audio_only_passes_through(tmp_path, monkeypatch):
    """No frames (audio-only job) -> the note stays text-only, no gallery."""
    transcript = _write_transcript("noillus", tmp_path)
    _stub_provider(
        monkeypatch, FakeOpenAIClient([_FakeResponse("# 笔记\n\n## 简介\n内容")])
    )

    result = generate_note(_llm_cfg(tmp_path), transcript, None, threading.Event())

    assert "data:image/jpeg" not in result.markdown
    assert "关键帧图集" not in result.markdown


def test_illustrated_note_caps_embedded_frames(tmp_path, monkeypatch):
    """30 frames -> capped at EMBED_FRAME_CAP (24) by even subsample.

    Vision is OFF here on purpose: this test pins the MECHANICAL gallery
    contract (one embed call per gallery frame). The vision path adds its
    own per-chunk embeds — covered in test_llm_vision.py.
    """
    paths = [f"/fake/frame_{i // 60:02d}_{i % 60:02d}.jpg" for i in range(0, 180, 6)]
    assert len(paths) == 30
    calls: list[str] = []

    def fake_embed(src: str) -> str:
        calls.append(src)
        return "data:image/jpeg;base64,FAKE"

    monkeypatch.setattr(notes_mod, "_embed_frame_data_uri", fake_embed)
    transcript = _write_transcript("cap", tmp_path)
    _stub_provider(
        monkeypatch, FakeOpenAIClient([_FakeResponse("# 笔记\n\n## 简介\n内容")])
    )

    result = generate_note(
        _llm_cfg(tmp_path, vision=False), transcript, {"frames": paths, "count": 30},
        threading.Event(),
    )

    md = result.markdown
    assert md.count("![关键帧") == notes_mod.EMBED_FRAME_CAP
    assert len(calls) == notes_mod.EMBED_FRAME_CAP
    # Even subsample keeps temporal spread: first and last frames included.
    assert calls[0] == paths[0]
    assert paths[-1] in calls


def test_illustrated_note_missing_frames_stay_text_only(tmp_path, monkeypatch):
    """A missing frame file skips that image; the note still generates."""
    transcript = _write_transcript("missing", tmp_path)
    _stub_provider(
        monkeypatch, FakeOpenAIClient([_FakeResponse("# 笔记\n\n## 简介\n内容")])
    )

    result = generate_note(
        _llm_cfg(tmp_path),
        transcript,
        {"frames": ["/nonexistent/frame_00_00.jpg"], "count": 1},
        threading.Event(),
    )

    assert "data:image/jpeg" not in result.markdown
    assert "关键帧图集" not in result.markdown
    # The deterministic timeline section is still there — illustration is
    # additive and never removes content.
    assert "关键帧时间线" in result.markdown
