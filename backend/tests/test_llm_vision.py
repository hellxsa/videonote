"""Vision input (2027-01-01): keyframes ride the gateway call as image blocks.

The operator gateway is multimodal (verified live: red/blue probe images
answered correctly), so the notes and slides stages send frames and the
model pairs text with picture CONTENT. This file covers:

- the message builders (multimodal shape, strip for fallback);
- the choke-point degradation (gateway rejects images -> one text-only
  retry, then text-only for the rest of the job — a job never fails
  because a gateway lacks vision);
- the notes vision path (windowed per-chunk frames, embed cache, marker
  resolution, mechanical fallback when no markers);
- the slides vision path (content-based pick instruction, image blocks on
  first call AND the validation retry, missing-frame skip).

All LLM calls are faked; no gateway involved.
"""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

from engine import notes as notes_mod
from engine import slides as slides_mod
from engine.config import JobConfig, LLMConfig
from engine.llm_base import (
    GatewayChokePoint,
    _looks_like_vision_unsupported,
    message_has_images,
    multimodal_user_message,
    strip_image_blocks,
)

FAKE_URI = "data:image/jpeg;base64,FAKE"


# ---------------------------------------------------------------------------
# Message builders
# ---------------------------------------------------------------------------


def test_multimodal_message_shape():
    m = multimodal_user_message("prompt", [("关键帧 [00:12] f.jpg", FAKE_URI)])
    assert m["role"] == "user"
    content = m["content"]
    assert isinstance(content, list)
    assert content[0] == {"type": "text", "text": "prompt"}
    assert content[1]["type"] == "text" and "00:12" in content[1]["text"]
    assert content[2]["type"] == "image_url"
    assert content[2]["image_url"]["url"] == FAKE_URI
    assert message_has_images([m]) is True
    assert message_has_images([{"role": "user", "content": "plain"}]) is False


def test_strip_image_blocks_keeps_text_only():
    m = multimodal_user_message("first", [("label-line", FAKE_URI)])
    stripped = strip_image_blocks([m, {"role": "system", "content": "sys"}])
    assert stripped[1] == {"role": "system", "content": "sys"}
    content = stripped[0]["content"]
    assert isinstance(content, str)
    assert "first" in content and "label-line" in content
    assert FAKE_URI not in content
    assert message_has_images(stripped) is False


# ---------------------------------------------------------------------------
# Degradation classifier + choke-point behaviour
# ---------------------------------------------------------------------------


class _StatusError(Exception):
    def __init__(self, status: int, msg: str):
        super().__init__(msg)
        self.status_code = status


def test_vision_unsupported_classifier():
    assert _looks_like_vision_unsupported(
        _StatusError(400, "this model does not support image input")
    )
    assert _looks_like_vision_unsupported(_StatusError(415, "multimodal rejected"))
    # 5xx is a transient failure, not a modality verdict -> retryable, keep images.
    assert not _looks_like_vision_unsupported(_StatusError(500, "image input exploded"))
    # 4xx without a modality hint (e.g. context length) -> not a vision verdict.
    assert not _looks_like_vision_unsupported(_StatusError(400, "context length exceeded"))
    # No status at all (network error) -> never degrade.
    assert not _looks_like_vision_unsupported(Exception("image input"))


class _Host(GatewayChokePoint):
    """Minimal host: the mixin contract without the vendored ancestor."""

    def __init__(self, client):
        self.client = client
        self.model = "fake"
        self.temperature = 0
        self._max_retry_attempts = 1
        self._retry_base_backoff = 0
        self._init_gateway()

    @staticmethod
    def _is_retryable_error(exc):
        return False

    @staticmethod
    def _is_temperature_unsupported_error(exc):
        return False


class _RejectingCompletions:
    """Rejects image-bearing calls with a 400; answers text-only calls."""

    def __init__(self):
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if message_has_images(kwargs["messages"]):
            raise _StatusError(400, "This model does not support image input")
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="ok"), finish_reason="stop"
                )
            ],
            usage=None,
        )


def test_do_create_degrades_to_text_only_once():
    comps = _RejectingCompletions()
    host = _Host(SimpleNamespace(chat=SimpleNamespace(completions=comps)))
    messages = [multimodal_user_message("hi", [("f", FAKE_URI)])]
    resp = host._do_create(messages)
    assert resp.choices[0].message.content == "ok"
    assert host._vision_degraded is True
    assert len(comps.calls) == 2
    second = comps.calls[1]["messages"]
    assert not message_has_images(second)
    assert "hi" in second[0]["content"]


def test_do_create_keeps_images_on_5xx():
    class _Boom:
        def __init__(self):
            self.calls = 0

        def create(self, **kwargs):
            self.calls += 1
            raise _StatusError(500, "image input exploded")

    comps = _Boom()
    host = _Host(SimpleNamespace(chat=SimpleNamespace(completions=comps)))
    with pytest.raises(_StatusError):
        host._do_create([multimodal_user_message("hi", [("f", FAKE_URI)])])
    assert host._vision_degraded is False
    assert comps.calls == 1  # no degradation retry


# ---------------------------------------------------------------------------
# Fakes for the stage facades
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, content):
        self.choices = [
            SimpleNamespace(
                message=SimpleNamespace(content=content, reasoning_content=None),
                finish_reason="stop",
            )
        ]
        self.usage = None


class _FakeCompletions:
    """Pops one response per call; the LAST response repeats forever."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        content = (
            self._responses.pop(0)
            if len(self._responses) > 1
            else self._responses[0]
        )
        return _FakeResponse(content)


class _FakeClient:
    def __init__(self, responses):
        self.chat = SimpleNamespace(completions=_FakeCompletions(responses))


def _stub_provider(monkeypatch, module, client):
    class _StubProvider:
        def __init__(self, api_key, base_url, proxy_url=None):
            self._client = client

        @property
        def get_client(self):
            return self._client

    monkeypatch.setattr(module, "OpenAICompatibleProvider", _StubProvider)


def _cfg(tmp_path, *, vision=True) -> JobConfig:
    return JobConfig(
        job_dir=tmp_path,
        llm=LLMConfig(
            base_url="http://fake-gateway/v1", api_key="k", model="m", vision=vision
        ),
    )


def _write_transcript(tmp_path, segments):
    gen = tmp_path / "gen"
    gen.mkdir(parents=True, exist_ok=True)
    path = gen / "transcript.json"
    path.write_text(
        json.dumps({"language": "zh", "full_text": "", "segments": segments}),
        encoding="utf-8",
    )
    return path


# ---------------------------------------------------------------------------
# Notes: windowed per-chunk frames + marker resolution
# ---------------------------------------------------------------------------


def test_frame_block_vision_header():
    meta = {"frames": ["/x/frame_00_10.jpg"], "count": 1}
    text_block = notes_mod._build_frame_block(meta)
    assert "不会向模型发送任何截图" in text_block
    vision_block = notes_mod._build_frame_block(meta, vision=True)
    assert "不会向模型发送任何截图" not in vision_block
    assert "[00:10]" in vision_block


def test_segment_window():
    assert notes_mod._segment_window(
        [{"start": 5.0, "end": 9.0}, {"start": 0.0, "end": 4.0}]
    ) == (0.0, 9.0)
    assert notes_mod._segment_window([]) is None
    assert notes_mod._segment_window([{"start": "x", "end": 1.0}]) is None
    assert notes_mod._segment_window([SimpleNamespace(start=1.0, end=2.0)]) == (1.0, 2.0)


def test_vision_note_attaches_in_window_frames(tmp_path, monkeypatch):
    """Only frames near the chunk's time range ride along; embed is cached
    across the chunker's estimation calls."""
    embedded: list[str] = []

    def fake_embed(src: str) -> str:
        embedded.append(src)
        return FAKE_URI

    monkeypatch.setattr(notes_mod, "_embed_frame_data_uri", fake_embed)
    frames = [
        str(tmp_path / "gen" / "frames" / "frame_00_10.jpg"),  # 10s  -> in window
        str(tmp_path / "gen" / "frames" / "frame_05_00.jpg"),  # 300s -> out
    ]
    transcript = _write_transcript(
        tmp_path,
        [
            {"start": 0.0, "end": 30.0, "text": "开头"},
            {"start": 30.0, "end": 60.0, "text": "继续"},
        ],
    )
    client = _FakeClient(["# 笔记\n## 简介\n正文"])
    _stub_provider(monkeypatch, notes_mod, client)

    result = notes_mod.generate_note(
        _cfg(tmp_path), transcript, {"frames": frames, "count": 2}, threading.Event()
    )

    messages = client.chat.completions.calls[0]["messages"]
    content = messages[0]["content"]
    assert isinstance(content, list)
    image_blocks = [b for b in content if b.get("type") == "image_url"]
    assert len(image_blocks) == 1  # only the in-window frame
    texts = [b["text"] for b in content if b.get("type") == "text"]
    assert any("关键帧 [00:10]" in t for t in texts)
    assert any("{frame:MM:SS}" in t for t in texts)  # marker instructions
    # The model placed no markers -> mechanical cover+gallery fallback.
    assert "关键帧图集" in result.markdown
    # Embed cache: estimation calls + the real call share ONE embed of the
    # in-window frame; the mechanical gallery then embeds every frame once
    # (both of them — the gallery is not windowed).
    assert embedded[0] == frames[0]
    assert embedded.count(frames[0]) == 2  # 1 vision (cached) + 1 gallery
    assert embedded.count(frames[1]) == 1  # gallery only: never rode the prompt


def test_vision_note_markers_resolve_inline(tmp_path, monkeypatch):
    monkeypatch.setattr(notes_mod, "_embed_frame_data_uri", lambda src: FAKE_URI)
    frames = [str(tmp_path / "gen" / "frames" / "frame_00_10.jpg")]
    transcript = _write_transcript(
        tmp_path, [{"start": 0.0, "end": 30.0, "text": "x"}]
    )
    model_md = (
        "# 笔记\n\n## 分章节要点\n\n### [00:00] 章节一\n\n- 要点一\n\n"
        "{{frame:00:10}}\n\n## 金句引用\n"
    )
    client = _FakeClient([model_md])
    _stub_provider(monkeypatch, notes_mod, client)

    result = notes_mod.generate_note(
        _cfg(tmp_path), transcript, {"frames": frames, "count": 1}, threading.Event()
    )

    md = result.markdown
    assert f"![关键帧 00:10]({FAKE_URI})" in md
    assert "{{frame:" not in md
    # Content-driven placement wins: no mechanical gallery on top.
    assert "关键帧图集" not in md
    assert md.index("![关键帧 00:10") > md.index("- 要点一")


def test_vision_note_unknown_marker_dropped(tmp_path, monkeypatch):
    """A marker whose timestamp matches no frame is removed, never left raw;
    with nothing embedded the mechanical fallback still applies."""
    monkeypatch.setattr(notes_mod, "_embed_frame_data_uri", lambda src: FAKE_URI)
    frames = [str(tmp_path / "gen" / "frames" / "frame_00_10.jpg")]
    transcript = _write_transcript(
        tmp_path, [{"start": 0.0, "end": 30.0, "text": "x"}]
    )
    model_md = "# 笔记\n\n{{frame:09:99}}\n\n## 简介\n正文\n"
    client = _FakeClient([model_md])
    _stub_provider(monkeypatch, notes_mod, client)

    result = notes_mod.generate_note(
        _cfg(tmp_path), transcript, {"frames": frames, "count": 1}, threading.Event()
    )

    assert "{{frame:" not in result.markdown
    assert "关键帧图集" in result.markdown  # mechanical fallback (0 embedded)


def test_single_brace_markers_resolve(tmp_path, monkeypatch):
    """Live evidence (job 17e2fce4): the model emits {frame:MM:SS} with ONE
    brace pair — the parser must accept both brace counts."""
    monkeypatch.setattr(notes_mod, "_embed_frame_data_uri", lambda src: FAKE_URI)
    frames = [str(tmp_path / "gen" / "frames" / "frame_00_10.jpg")]
    transcript = _write_transcript(
        tmp_path, [{"start": 0.0, "end": 30.0, "text": "x"}]
    )
    model_md = "# 笔记\n\n## 分章节要点\n\n### [00:00] 章节\n\n- 要点\n\n{frame:00:10}\n"
    client = _FakeClient([model_md])
    _stub_provider(monkeypatch, notes_mod, client)

    result = notes_mod.generate_note(
        _cfg(tmp_path), transcript, {"frames": frames, "count": 1}, threading.Event()
    )

    md = result.markdown
    assert f"![关键帧 00:10]({FAKE_URI})" in md
    assert "{frame:" not in md
    assert "关键帧图集" not in md


def test_vision_off_keeps_text_prompt(tmp_path, monkeypatch):
    monkeypatch.setattr(notes_mod, "_embed_frame_data_uri", lambda src: FAKE_URI)
    frames = [str(tmp_path / "gen" / "frames" / "frame_00_10.jpg")]
    transcript = _write_transcript(
        tmp_path, [{"start": 0.0, "end": 30.0, "text": "x"}]
    )
    client = _FakeClient(["# 笔记\n## 简介\n正文"])
    _stub_provider(monkeypatch, notes_mod, client)

    notes_mod.generate_note(
        _cfg(tmp_path, vision=False),
        transcript,
        {"frames": frames, "count": 1},
        threading.Event(),
    )

    content = client.chat.completions.calls[0]["messages"][0]["content"]
    assert isinstance(content, str)  # no image blocks, no marker block


# ---------------------------------------------------------------------------
# Slides: content-based frame picks
# ---------------------------------------------------------------------------

_VALID_SLIDES = json.dumps(
    {
        "title": "t",
        "theme": "clean-dark",
        "slides": [
            {"layout": "title", "title": "t", "bullets": [], "image": None},
            {
                "layout": "image-right",
                "title": "s",
                "bullets": ["a"],
                "image": "frames/frame_00_10.jpg",
            },
        ],
    }
)


def _slides_fixture(tmp_path, monkeypatch):
    gen = tmp_path / "gen"
    (gen / "frames").mkdir(parents=True)
    (gen / "frames" / "frame_00_10.jpg").write_bytes(b"x")
    (gen / "note.md").write_text("# 笔记\n正文", encoding="utf-8")
    monkeypatch.setattr(slides_mod, "embed_frame_data_uri", lambda src: FAKE_URI)
    return gen


def test_slides_prompt_vision_note():
    refs = ["frames/frame_00_10.jpg"]
    text = slides_mod._build_prompt("笔记", "标题", refs)
    assert "候选帧图片" not in text
    vision = slides_mod._build_prompt("笔记", "标题", refs, vision=True)
    assert "候选帧图片" in vision and "画面内容" in vision


def test_slides_prompt_structure_agnostic():
    """2027-01-01: the note contract changed to the teaching-expert prompt
    (no fixed 分章节要点/金句引用 sections) — the slides prompt must not
    reference the old section names."""
    text = slides_mod._build_prompt("笔记", "标题", [])
    assert "分章节要点" not in text
    assert "金句引用" not in text
    assert "主要章节/知识主题" in text


def test_load_frame_images_skips_missing(tmp_path, monkeypatch):
    gen = tmp_path / "gen"
    (gen / "frames").mkdir(parents=True)
    (gen / "frames" / "frame_00_10.jpg").write_bytes(b"x")
    monkeypatch.setattr(slides_mod, "embed_frame_data_uri", lambda src: FAKE_URI)
    images = slides_mod._load_frame_images(
        gen, ["frames/frame_00_10.jpg", "frames/frame_99_99.jpg"]
    )
    assert len(images) == 1
    assert "00:10" in images[0][0]
    assert images[0][1] == FAKE_URI


def test_generate_slides_vision_messages(tmp_path, monkeypatch):
    gen = _slides_fixture(tmp_path, monkeypatch)
    client = _FakeClient([_VALID_SLIDES])
    _stub_provider(monkeypatch, slides_mod, client)

    result = slides_mod.generate_slides(
        _cfg(tmp_path),
        gen / "note.md",
        {"frames": [str(gen / "frames" / "frame_00_10.jpg")], "count": 1},
        threading.Event(),
        title="t",
    )

    assert result.spec is not None
    content = client.chat.completions.calls[0]["messages"][0]["content"]
    assert isinstance(content, list)
    assert any(b.get("type") == "image_url" for b in content)
    texts = [b["text"] for b in content if b.get("type") == "text"]
    assert any("候选帧图片" in t for t in texts)


def test_generate_slides_vision_retry_carries_images(tmp_path, monkeypatch):
    """The validation retry re-attaches the same pictures (vision
    consistency across attempts)."""
    gen = _slides_fixture(tmp_path, monkeypatch)
    client = _FakeClient(["not json at all", _VALID_SLIDES])
    _stub_provider(monkeypatch, slides_mod, client)

    result = slides_mod.generate_slides(
        _cfg(tmp_path),
        gen / "note.md",
        {"frames": [str(gen / "frames" / "frame_00_10.jpg")], "count": 1},
        threading.Event(),
        title="t",
    )

    assert result.attempts == 2
    assert len(client.chat.completions.calls) == 2
    retry_content = client.chat.completions.calls[1]["messages"][0]["content"]
    assert isinstance(retry_content, list)
    assert any(b.get("type") == "image_url" for b in retry_content)


def test_generate_slides_vision_off_text_only(tmp_path, monkeypatch):
    gen = _slides_fixture(tmp_path, monkeypatch)
    client = _FakeClient([_VALID_SLIDES])
    _stub_provider(monkeypatch, slides_mod, client)

    slides_mod.generate_slides(
        _cfg(tmp_path, vision=False),
        gen / "note.md",
        {"frames": [str(gen / "frames" / "frame_00_10.jpg")], "count": 1},
        threading.Event(),
        title="t",
    )

    content = client.chat.completions.calls[0]["messages"][0]["content"]
    assert isinstance(content, str)
    assert "候选帧图片" not in content


# ---------------------------------------------------------------------------
# Chunker estimation: nested image format must cost a fixed per-image price
# ---------------------------------------------------------------------------


def test_chunker_nested_image_estimate_is_fixed_cost():
    """Vendor estimator site-patch (2027-01-01): the OpenAI NESTED image
    format (``image_url: {url: ...}``) must cost _TOKENS_PER_IMAGE, not
    base64 characters. Live failure (job 0059c76f): 12 dense early frames
    counted ~8.7k tokens/image -> 104k estimate > 96k budget -> the
    chunker raised 'single segment too large to fit request'."""
    from engine.vendor.gpt.request_chunker import (
        _TOKENS_PER_IMAGE,
        RequestChunker,
    )

    big_b64 = "A" * 40000  # ~10k "tokens" if counted by characters
    msg = multimodal_user_message("正文", [("f", "data:image/jpeg;base64," + big_b64)])
    rc = RequestChunker(lambda s, iu, **kw: [msg], 45 * 1024 * 1024)
    est = rc._estimate_tokens([msg])
    assert est < 2 * _TOKENS_PER_IMAGE  # fixed cost + text, not ~10000


def test_dense_frames_chunk_fits_real_budget(tmp_path, monkeypatch):
    """Regression for job 0059c76f: a chunk carrying the 12-frame cap must
    still fit the real per-chunk budget in estimation."""
    monkeypatch.setattr(
        notes_mod,
        "_embed_frame_data_uri",
        lambda src: "data:image/jpeg;base64," + "A" * 40000,
    )
    frames = [
        str(tmp_path / "gen" / "frames" / f"frame_00_{i:02d}.jpg")
        for i in range(0, 60, 2)
    ]  # 30 frames, dense in the first minute
    gpt = notes_mod._NoteGPT(
        client=None,
        model="m",
        frame_block=notes_mod._build_frame_block(
            {"frames": frames, "count": 30}, vision=True
        ),
        frames=frames,
        vision=True,
        max_tokens_per_chunk=98304,
    )
    segs = [SimpleNamespace(start=0.0, end=3.0, text="开场白")]
    msgs = gpt.create_messages(segs, title="t", tags="")
    content = msgs[0]["content"]
    assert sum(1 for b in content if b.get("type") == "image_url") == 12

    from engine.vendor.gpt.request_chunker import RequestChunker

    rc = RequestChunker(
        lambda s, iu, **kw: msgs, 45 * 1024 * 1024, max_tokens=98304 - 2000
    )
    assert rc._fits(segs, [], title="t", tags="")
