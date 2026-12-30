"""Slides facade tests (WP-7): validation, retry-once-with-feedback, fence
stripping, note_missing, usage accumulation. The LLM is ALWAYS stubbed
(fake OpenAI client injected where engine.slides builds the provider) —
no network, no real LLM calls. Same stub pattern as test_worker_note.py.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from engine.config import JobConfig, LLMConfig
from engine.errors import LLMNotConfiguredError, NoteMissingError, SlidesInvalidError
from engine.slides import (
    BULLET_MAX,
    FRAME_REF_LIMIT,
    MAX_BULLETS,
    SLIDE_TITLE_MAX,
    SlidesResult,
    SlidesSpec,
    available_frame_refs,
    cap_frame_refs,
    generate_slides,
    validate_slides_text,
)

FIXTURES = Path(__file__).parent / "fixtures"

FRAME_REFS = ["frames/frame_00_06.jpg", "frames/frame_00_12.jpg"]


# ---------------------------------------------------------------------------
# Fake OpenAI client (same shape as the note facade tests).
# ---------------------------------------------------------------------------


class _FakeUsage:
    def __init__(self, prompt=100, completion=50, reasoning=20):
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
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        item = self._responses.pop(0) if len(self._responses) > 1 else self._responses[0]
        return item


class FakeOpenAIClient:
    def __init__(self, responses):
        self.chat = SimpleNamespace(completions=_FakeCompletions(responses))


def _stub_provider(monkeypatch, client: FakeOpenAIClient) -> FakeOpenAIClient:
    class _StubProvider:
        def __init__(self, api_key, base_url, proxy_url=None):
            self._client = client

        @property
        def get_client(self):
            return self._client

    from engine import slides as slides_mod

    monkeypatch.setattr(slides_mod, "OpenAICompatibleProvider", _StubProvider)
    return client


def _llm_cfg(tmp_path) -> JobConfig:
    return JobConfig(
        job_dir=tmp_path,
        llm=LLMConfig(
            base_url="http://fake-gateway/v1", api_key="fake-key", model="fake-model"
        ),
    )


def _write_note(tmp_path: Path, text: str = "# 笔记\n\n## 简介\nstub。\n") -> Path:
    gen = tmp_path / "gen"
    gen.mkdir(parents=True, exist_ok=True)
    note = gen / "note.md"
    note.write_text(text, encoding="utf-8")
    return note


def _valid_json(theme: str = "clean-dark") -> str:
    return json.dumps(
        {
            "title": "测试",
            "theme": theme,
            "slides": [
                {"layout": "title", "title": "测试"},
                {"layout": "bullets", "title": "要点", "bullets": ["一", "二"]},
            ],
        },
        ensure_ascii=False,
    )


# ---------------------------------------------------------------------------
# Schema validation (kickoff decision #2 rules).
# ---------------------------------------------------------------------------


def test_valid_fixture_passes():
    text = (FIXTURES / "slides_valid.json").read_text(encoding="utf-8")
    spec, errors = validate_slides_text(text, FRAME_REFS)
    assert errors == []
    assert spec is not None
    assert len(spec.slides) == 6
    assert {s.layout for s in spec.slides} == {
        "title", "bullets", "image-right", "image-full", "section", "quote",
    }


def test_bad_layout_rejected():
    data = json.loads(_valid_json())
    data["slides"][1]["layout"] = "two-column"
    spec, errors = validate_slides_text(json.dumps(data), FRAME_REFS)
    assert spec is None
    assert any("layout" in e for e in errors)


def test_title_too_long_rejected():
    data = json.loads(_valid_json())
    data["slides"][1]["title"] = "超" * (SLIDE_TITLE_MAX + 1)
    spec, errors = validate_slides_text(json.dumps(data), FRAME_REFS)
    assert spec is None
    assert any("title" in e for e in errors)


def test_bullet_count_and_length_rejected():
    data = json.loads(_valid_json())
    data["slides"][1]["bullets"] = ["要点"] * (MAX_BULLETS + 1)
    spec, errors = validate_slides_text(json.dumps(data), FRAME_REFS)
    assert spec is None
    assert any("bullets" in e for e in errors)

    data = json.loads(_valid_json())
    data["slides"][1]["bullets"] = ["长" * (BULLET_MAX + 1)]
    spec, errors = validate_slides_text(json.dumps(data), FRAME_REFS)
    assert spec is None
    assert any(str(BULLET_MAX) in e or "bullets" in e for e in errors)


def test_unknown_theme_rejected():
    spec, errors = validate_slides_text(_valid_json(theme="neon-green"), FRAME_REFS)
    assert spec is None
    assert any("theme" in e for e in errors)


def test_unknown_image_ref_rejected():
    data = json.loads(_valid_json())
    data["slides"].append(
        {"layout": "image-right", "title": "图", "image": "frames/made_up.jpg"}
    )
    spec, errors = validate_slides_text(json.dumps(data), FRAME_REFS)
    assert spec is None
    assert any("image" in e and "made_up" in e for e in errors)


def test_code_fence_stripped():
    fenced = "```json\n" + _valid_json() + "\n```"
    spec, errors = validate_slides_text(fenced, FRAME_REFS)
    assert errors == []
    assert spec is not None


def test_malformed_json_is_a_validation_error():
    spec, errors = validate_slides_text("{not json at all", FRAME_REFS)
    assert spec is None
    assert errors and "JSON" in errors[0]


def test_available_frame_refs_relative_to_gen(tmp_path):
    gen = tmp_path / "gen"
    meta = {
        "frames": [
            str(gen / "frames" / "frame_00_06.jpg"),
            str(gen / "frames" / "frame_00_12.jpg"),
        ],
        "count": 2,
    }
    assert available_frame_refs(meta, gen) == [
        "frames/frame_00_06.jpg",
        "frames/frame_00_12.jpg",
    ]
    assert available_frame_refs(None, gen) == []
    # Odd path outside gen/ falls back to the basename (defensive).
    assert available_frame_refs({"frames": ["/elsewhere/x.jpg"]}, gen) == ["x.jpg"]


def test_cap_frame_refs_even_spacing():
    refs = [f"frames/frame_{i:02d}_00.jpg" for i in range(60)]
    capped = cap_frame_refs(refs)
    assert len(capped) == FRAME_REF_LIMIT
    # First and last survive; order preserved; no duplicates.
    assert capped[0] == refs[0] and capped[-1] == refs[-1]
    assert len(set(capped)) == len(capped)
    indices = [refs.index(r) for r in capped]
    assert indices == sorted(indices)
    # Short lists pass through untouched.
    short = refs[:5]
    assert cap_frame_refs(short) == short
    assert cap_frame_refs([]) == []


# ---------------------------------------------------------------------------
# generate_slides facade: retry-once-with-feedback, stable codes, usage.
# ---------------------------------------------------------------------------


def test_happy_path_single_call(tmp_path, monkeypatch):
    note = _write_note(tmp_path)
    client = FakeOpenAIClient([_FakeResponse(_valid_json())])
    _stub_provider(monkeypatch, client)

    result = generate_slides(_llm_cfg(tmp_path), note, None, threading.Event(), title="测试")

    assert isinstance(result, SlidesResult)
    assert result.attempts == 1
    assert result.llm_calls == 1
    assert len(client.chat.completions.calls) == 1
    assert result.spec.title == "测试"
    # Usage accumulation (cost baseline, WP-6 precedent).
    assert result.prompt_tokens == 100
    assert result.completion_tokens == 50
    assert result.reasoning_tokens == 20
    assert result.total_tokens == 150
    assert result.wall_time_s >= 0.0


def test_retry_once_with_feedback_then_success(tmp_path, monkeypatch):
    note = _write_note(tmp_path)
    bad = json.dumps(
        {
            "title": "测试",
            "theme": "clean-dark",
            "slides": [{"layout": "nonsense", "title": "x"}],
        }
    )
    client = FakeOpenAIClient([_FakeResponse(bad), _FakeResponse(_valid_json())])
    _stub_provider(monkeypatch, client)

    result = generate_slides(_llm_cfg(tmp_path), note, None, None)

    assert result.attempts == 2
    assert result.llm_calls == 2
    assert len(client.chat.completions.calls) == 2
    # The feedback call must carry the SPECIFIC validation errors.
    feedback = client.chat.completions.calls[1]["messages"][0]["content"]
    assert "layout" in feedback
    assert "nonsense" in feedback
    assert result.spec is not None


def test_retry_still_bad_raises_slides_invalid(tmp_path, monkeypatch):
    note = _write_note(tmp_path)
    bad = json.dumps(
        {
            "title": "测试",
            "theme": "clean-dark",
            "slides": [{"layout": "nonsense", "title": "x"}],
        }
    )
    client = FakeOpenAIClient([_FakeResponse(bad), _FakeResponse(bad)])
    _stub_provider(monkeypatch, client)

    with pytest.raises(SlidesInvalidError) as exc_info:
        generate_slides(_llm_cfg(tmp_path), note, None, None)
    assert exc_info.value.code == "slides_invalid"
    assert len(client.chat.completions.calls) == 2  # exactly one retry, no more


def test_malformed_json_retries_then_invalid(tmp_path, monkeypatch):
    note = _write_note(tmp_path)
    client = FakeOpenAIClient([_FakeResponse("{oops"), _FakeResponse("{oops again")])
    _stub_provider(monkeypatch, client)

    with pytest.raises(SlidesInvalidError):
        generate_slides(_llm_cfg(tmp_path), note, None, None)
    assert len(client.chat.completions.calls) == 2


def test_note_missing_stable_code(tmp_path, monkeypatch):
    client = FakeOpenAIClient([_FakeResponse(_valid_json())])
    _stub_provider(monkeypatch, client)
    # No note.md written at all.
    with pytest.raises(NoteMissingError) as exc_info:
        generate_slides(_llm_cfg(tmp_path), tmp_path / "gen" / "note.md", None, None)
    assert exc_info.value.code == "note_missing"
    # The LLM must never run for a missing note.
    assert client.chat.completions.calls == []


def test_empty_note_is_note_missing(tmp_path, monkeypatch):
    note = _write_note(tmp_path, "   \n")
    client = FakeOpenAIClient([_FakeResponse(_valid_json())])
    _stub_provider(monkeypatch, client)
    with pytest.raises(NoteMissingError):
        generate_slides(_llm_cfg(tmp_path), note, None, None)


def test_llm_not_configured(tmp_path):
    note = _write_note(tmp_path)
    cfg = JobConfig(job_dir=tmp_path)  # llm=None
    with pytest.raises(LLMNotConfiguredError) as exc_info:
        generate_slides(cfg, note, None, None)
    assert exc_info.value.code == "llm_not_configured"


def test_cancel_before_call_writes_nothing(tmp_path, monkeypatch):
    note = _write_note(tmp_path)
    client = FakeOpenAIClient([_FakeResponse(_valid_json())])
    _stub_provider(monkeypatch, client)
    from engine.vendor.exceptions.task import TaskCancelledError

    # Pre-set the event: the facade must stop before any LLM call.
    event = threading.Event()
    event.set()
    with pytest.raises(TaskCancelledError):
        generate_slides(_llm_cfg(tmp_path), note, None, event)
    assert client.chat.completions.calls == []


def test_prompt_contains_note_frames_and_constraints(tmp_path, monkeypatch):
    note = _write_note(tmp_path, "# 我的视频笔记\n\n## 简介\n独特内容标记XYZ。\n")
    client = FakeOpenAIClient([_FakeResponse(_valid_json())])
    _stub_provider(monkeypatch, client)
    frames_meta = {
        "frames": [str(tmp_path / "gen" / "frames" / "frame_00_06.jpg")],
        "count": 1,
    }

    generate_slides(_llm_cfg(tmp_path), note, frames_meta, None, title="我的视频")

    prompt = client.chat.completions.calls[0]["messages"][0]["content"]
    assert "独特内容标记XYZ" in prompt  # the note IS the input
    assert "frames/frame_00_06.jpg" in prompt  # available refs listed
    assert "[00:06] frames/frame_00_06.jpg" in prompt  # timeline text
    assert "clean-dark" in prompt and "paper-light" in prompt  # theme whitelist
    assert "我的视频" in prompt
    # String content, not a multimodal array (issue #282 semantics).
    assert isinstance(client.chat.completions.calls[0]["messages"][0]["content"], str)


def test_spec_dump_roundtrips():
    data = json.loads(_valid_json())
    spec = SlidesSpec.model_validate(data)
    dumped = spec.model_dump(mode="json", exclude_none=True)
    re_spec, errors = validate_slides_text(json.dumps(dumped), FRAME_REFS)
    assert errors == []
    assert re_spec is not None and len(re_spec.slides) == len(spec.slides)
