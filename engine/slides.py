"""Slides facade (WP-7): gen/note.md -> validated slides.json (via the LLM).

SITE facade — not vendored. The plan (section 5) fixes the slides.json
contract; this module is the only producer:

    note.md (WP-6's structured note: chapters/points/quotes with timestamps)
      + video title + frame timeline text + the available-frames list
      -> ONE un-chunked gateway call (n_ctx fits any corpus transcript)
      -> fences stripped -> JSON -> pydantic validation
      -> on failure: ONE retry with the specific errors fed back
      -> still bad: SlidesInvalidError (code ``slides_invalid``)

Design decisions (WP-7 kickoff, binding):

- INPUT IS note.md, NOT the raw transcript: the note IS the transcript
  outline the plan asks for, and one coherent call beats chunking a deck.
  A missing/empty note.md fails with the stable code ``note_missing`` —
  the facade never silently re-summarizes.
- VALIDATION RULES (plan section 5 + kickoff): layout whitelist; title
  <=60 chars; <=8 bullets, each <=120 chars; notes <=600 chars; deck title
  <=120; 1..40 slides; theme whitelist (engine.themes); image refs must
  come from the provided available-frames list (paths relative to gen/).
  Any violation -> retry ONCE with the errors fed back -> ``slides_invalid``.
- IMAGE DEGRADE is NOT a validation failure: a ref that is in the list but
  whose file is gone from disk is dropped at RENDER time (engine.
  pptx_render), keeping the slide as text — plan WP-7 unit box: degrade,
  not fail. Validation only checks list membership.
- JSON robustness: the model is told "JSON only, no fences" but reasoning
  models fence anyway; an outer ``` fence is stripped before json.loads.
  Unparseable JSON counts as a validation error (same retry path).

LLM plumbing (null-content retry, budget handling, usage accumulation) is
the SHARED choke point extracted into ``engine.llm_base`` (WP-7) — the same
machinery WP-6's note facade uses, zero duplication.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from engine.config import JobConfig
from engine.errors import (
    LLMNotConfiguredError,
    NoteMissingError,
    SlidesInvalidError,
)
from engine.frames import _filename_seconds, embed_frame_data_uri
from engine.llm_base import (
    DEFAULT_MAX_TOKENS,
    RETRY_MAX_TOKENS,
    GatewayChokePoint,
    multimodal_user_message,
)
from engine.themes import DEFAULT_THEME, THEME_NAMES
from engine.vendor.exceptions.task import check_cancel
from engine.vendor.gpt.provider.OpenAI_compatible_provider import (
    OpenAICompatibleProvider,
)
from engine.vendor.gpt.universal_gpt import UniversalGPT

logger = logging.getLogger(__name__)

# ---- schema constants (the documented caps; kickoff decision #2) -----------
LayoutName = Literal["title", "bullets", "image-right", "image-full", "section", "quote"]
LAYOUT_WHITELIST: tuple[str, ...] = (
    "title", "bullets", "image-right", "image-full", "section", "quote",
)
DECK_TITLE_MAX = 120
SLIDE_TITLE_MAX = 60
MAX_BULLETS = 8
BULLET_MAX = 120
NOTES_MAX = 600
MIN_SLIDES = 1
MAX_SLIDES = 40  # the prompt asks 8-20 typical; this is the hard ceiling
# How many frame candidates the prompt offers for image slides (evenly
# spaced out of the full list — see cap_frame_refs; live WP-7 probing:
# long lists make the model fabricate filenames instead of copying).
FRAME_REF_LIMIT = 16


class SlideSpec(BaseModel):
    """One slide of the plan section-5 contract."""

    model_config = ConfigDict(extra="ignore")

    layout: LayoutName
    title: str = Field(default="", max_length=SLIDE_TITLE_MAX)
    bullets: list[str] = Field(default_factory=list, max_length=MAX_BULLETS)
    image: str | None = None
    notes: str | None = Field(default=None, max_length=NOTES_MAX)
    time_ref: float | None = Field(default=None, ge=0)

    @field_validator("bullets")
    @classmethod
    def _bullet_length(cls, value: list[str]) -> list[str]:
        for i, bullet in enumerate(value):
            if len(bullet) > BULLET_MAX:
                raise ValueError(
                    f"bullets[{i}] 超过 {BULLET_MAX} 字（实际 {len(bullet)}）"
                )
        return value


class SlidesSpec(BaseModel):
    """The whole slides.json object (plan section 5)."""

    model_config = ConfigDict(extra="ignore")

    title: str = Field(default="", max_length=DECK_TITLE_MAX)
    theme: str = DEFAULT_THEME
    slides: list[SlideSpec] = Field(min_length=MIN_SLIDES, max_length=MAX_SLIDES)

    @field_validator("theme")
    @classmethod
    def _theme_whitelist(cls, value: str) -> str:
        if value not in THEME_NAMES:
            raise ValueError(
                f"theme 必须是 {', '.join(THEME_NAMES)} 之一（实际: {value!r}）"
            )
        return value


# --------------------------------------------------------------------------
# Prompt composition (Chinese, per kickoff decision #5).
# --------------------------------------------------------------------------

_SLIDES_PROMPT_TEMPLATE = (
    "你是一名专业的视频课程设计师。请根据下面的视频笔记，规划一份演示文稿（slides.json）。\n"
    "\n"
    "【视频标题】\n"
    "{title_block}\n"
    "\n"
    "【幻灯片大纲要求】\n"
    '1. 第 1 张必须是 layout="title" 的标题页：title 字段放视频标题（可精简到 60 字以内）。\n'
    '2. 笔记中的每个主要章节/知识主题对应 1 张幻灯片：内容重时用 layout="bullets"'
    '（3-6 条要点），过渡或总结性主题可用 layout="section"（只需 title）。\n'
    '3. 笔记中的原话引用或代表性结论里最有代表性的 1-3 句做成 layout="quote" 页：引文放在 '
    "bullets 数组里（只放 1 条，不超过 120 字），time_ref 填该引语的时间戳（秒）；"
    "笔记中没有引用类内容时跳过此类页。\n"
    '4. 【硬性要求】只要【可用帧文件列表】非空，就必须包含 2-4 张配图页：'
    'layout="image-right"（左文右图，3-5 条短要点）或 layout="image-full"（全屏大图，配一句标题）。'
    "image 字段必须从下方【可用帧文件列表】中逐字复制一个路径——不要改写、不要拼接、不要编造。"
    "只有列表为空（纯音频）时才允许所有 image 为 null。\n"
    "{image_example}"
    "5. 常规内容总共 8-20 张幻灯片；笔记特别长时最多 30 张。\n"
    "6. 每张幻灯片可填 notes（演讲者备注，不超过 600 字）与 time_ref"
    "（对应视频时间戳，单位秒，可选）。\n"
    "\n"
    "【版式白名单】title | bullets | image-right | image-full | section | quote\n"
    "【主题白名单】clean-dark（深色，默认）| paper-light（浅色）：theme 字段二选一。\n"
    "\n"
    "【硬性约束】\n"
    "1. 只输出一个 JSON 对象，不要用代码块包裹，不要任何解释文字。结构：\n"
    '{{"title": "视频标题", "theme": "clean-dark", "slides": ['
    '{{"layout": "title", "title": "...", "bullets": [], "image": null, '
    '"notes": "...", "time_ref": 0}}]}}\n'
    "2. 每页 title 不超过 60 字；bullets 不超过 8 条、每条不超过 120 字。\n"
    "3. image 只能取【可用帧文件列表】中的路径；列表为空时所有 image 必须为 null。\n"
    "4. 幻灯片内容只能来自下方视频笔记，禁止编造事实、数字或时间戳。\n"
    "5. 【可用帧文件列表】非空时，slides 中至少 2 张的 image 字段非 null（配图是硬性要求）。\n"
    "\n"
    "【可用帧文件列表】（image 字段唯一允许的取值，相对 gen/ 目录）\n"
    "{frames_list}\n"
    "{vision_note}"
    "\n"
    "【关键帧时间线】\n"
    "{frame_timeline}\n"
    "\n"
    "【视频笔记】\n"
    "---\n"
    "{note_text}\n"
    "---\n"
)

_SLIDES_RETRY_TEMPLATE = (
    "你上一次输出的 slides.json 未通过校验。请修正错误后，重新输出**完整的** JSON 对象。\n"
    "\n"
    "【校验错误】\n"
    "{errors}\n"
    "\n"
    "【你上一次的输出】\n"
    "{previous}\n"
    "\n"
    "要求与上次完全相同：只输出一个 JSON 对象，不要代码块，不要解释。\n"
    "版式白名单：title | bullets | image-right | image-full | section | quote；"
    "主题白名单：clean-dark | paper-light；\n"
    "每页 title ≤60 字，bullets ≤8 条且每条 ≤120 字，notes ≤600 字；"
    "image 只能取可用帧列表中的路径。\n"
    '幻灯片结构：{{"title": "...", "theme": "...", "slides": ['
    '{{"layout": "...", "title": "...", "bullets": [], "image": null, '
    '"notes": "...", "time_ref": 0}}]}}\n'
)


def _fmt_ts(seconds: float) -> str:
    """[mm:ss] / [h:mm:ss] — the note/frames timestamp convention."""
    total = int(seconds)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def available_frame_refs(frames_meta: dict | None, gen_dir: Path) -> list[str]:
    """The image refs the model may use: frame paths relative to gen/.

    Same source as the note stage's timeline (the FRAMES artifact meta);
    names carry the ``frame_{mm}_{ss}.jpg`` convention (engine.frames).
    Paths outside gen/ fall back to their basename (defensive; the frames
    stage always writes under gen/frames/).
    """
    if not frames_meta:
        return []
    frames = frames_meta.get("frames")
    if not isinstance(frames, list):
        return []
    gen_root = Path(gen_dir).resolve()
    refs: list[str] = []
    seen: set[str] = set()
    for entry in frames:
        if not isinstance(entry, str) or not entry:
            continue
        path = Path(entry)
        try:
            resolved = path.resolve()
            ref = PurePosixPath(resolved.relative_to(gen_root)).as_posix()
        except ValueError:
            ref = PurePosixPath(path.name).as_posix()
        if ref not in seen:
            seen.add(ref)
            refs.append(ref)
    return refs


def cap_frame_refs(refs: list[str], limit: int = FRAME_REF_LIMIT) -> list[str]:
    """Evenly-spaced subset of the available refs (order preserved).

    The frames stage can leave dozens of frames (interval + scene frames);
    a 60-entry list makes verbatim copying error-prone for the model (it
    starts fabricating plausible ``frame_{mm}_{ss}.jpg`` names instead —
    observed live in WP-7 probing). A deck needs 2-4 image slides, so
    ~16 evenly-spaced candidates keep copy fidelity high without biasing
    the pick. Validation uses the SAME capped list, so the contract stays
    single-sourced.
    """
    n = len(refs)
    if n <= limit:
        return list(refs)
    picks: list[str] = []
    seen: set[str] = set()
    for i in range(limit):
        idx = round(i * (n - 1) / (limit - 1))
        ref = refs[idx]
        if ref not in seen:
            seen.add(ref)
            picks.append(ref)
    return picks


def _frame_timeline_text(frame_refs: list[str]) -> str:
    """The timestamp lines for the prompt's 关键帧时间线 block."""
    if not frame_refs:
        return "无（纯音频内容，未提取关键帧）"
    lines = []
    for ref in frame_refs:
        seconds = _filename_seconds(PurePosixPath(ref).name)
        if seconds is not None:
            lines.append(f"- [{_fmt_ts(seconds)}] {ref}")
    return "\n".join(lines) if lines else "无"


_EMBEDDED_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(data:[^)]*\)")


def _strip_embedded_images(text: str) -> str:
    """Drop base64 image payloads from illustrated notes (2027-01-01).

    Illustrated notes embed keyframes as data URIs — hundreds of thousands
    of tokens that overflowed the slides call (live: a 545k-token prompt
    vs the gateway's 512k context, job 59412ebb). The LLM needs the note's
    TEXT, not the pixels: each embedded image collapses to its alt label
    (the ``MM:SS`` timestamp caption), keeping time_ref semantics intact.
    """
    return _EMBEDDED_IMAGE_RE.sub(lambda m: f"[{m.group(1)}]", text)


def _load_note_text(note_path: Path) -> str:
    """note.md content, with the stable ``note_missing`` failure.

    Embedded image payloads are stripped (see _strip_embedded_images) —
    the slides call consumes the note's text, never its base64.
    """
    try:
        text = Path(note_path).read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise NoteMissingError(
            f"note.md 不存在：{note_path}（ppt 阶段以结构化笔记为输入，"
            "不会退回原始转写稿）"
        ) from exc
    except OSError as exc:
        raise NoteMissingError(f"note.md 不可读：{exc}") from exc
    if not text.strip():
        raise NoteMissingError(f"note.md 为空：{note_path}")
    return _strip_embedded_images(text)


def _strip_code_fence(text: str) -> str:
    """Remove an outer ``` fence the model wrapped the whole JSON in."""
    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    body = stripped.split("\n", 1)[1] if "\n" in stripped else ""
    if body.rstrip().endswith("```"):
        body = body.rstrip()[:-3]
    return body.strip()


def _normalize_ref(ref: str) -> str:
    return PurePosixPath(ref.strip()).as_posix().lstrip("/")


def validate_slides_text(text: str, frame_refs: list[str]) -> tuple[SlidesSpec | None, list[str]]:
    """Parse + validate model output. Returns (spec, errors).

    ``errors`` is the full violation list (empty -> valid): pydantic field
    errors plus image refs outside the available-frames list. The caller
    feeds them back to the model once, then fails with ``slides_invalid``.
    """
    try:
        data = json.loads(_strip_code_fence(text))
    except ValueError as exc:
        return None, [f"JSON 解析失败：{exc}（输出必须是纯 JSON，不要用代码块包裹）"]
    if not isinstance(data, dict):
        return None, ["顶层必须是 JSON 对象 {\"title\": ..., \"theme\": ..., \"slides\": [...]}"]
    try:
        spec = SlidesSpec.model_validate(data)
    except ValidationError as exc:
        errors = []
        for err in exc.errors():
            loc = ".".join(str(part) for part in err["loc"]) or "(root)"
            errors.append(f"{loc}: {err['msg']}")
        return None, errors
    allowed = {_normalize_ref(ref) for ref in frame_refs}
    errors = []
    for i, slide in enumerate(spec.slides):
        if slide.image is None:
            continue
        ref = _normalize_ref(slide.image)
        if ref not in allowed:
            errors.append(
                f"slides[{i}].image: {slide.image!r} 不在可用帧文件列表中"
                "（只能原样选取列表里的路径，或置为 null）"
            )
    if errors:
        return None, errors
    return spec, []


class _SlidesGPT(GatewayChokePoint, UniversalGPT):
    """UniversalGPT specialised for the ONE un-chunked slides call.

    Inherits the shared choke point (budget + null-content retry + usage
    accumulation, engine.llm_base) and the vendored transient-retry /
    temperature-fallback machinery. Checkpoints are off: the stage's own
    ``gen/slides.json`` marker is the single resume mechanism.
    """

    def __init__(
        self,
        client,
        model: str,
        *,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        retry_max_tokens: int = RETRY_MAX_TOKENS,
        **kwargs,
    ):
        kwargs.pop("checkpoint_dir", None)  # forced off by this facade
        super().__init__(client, model, checkpoint_dir=None, **kwargs)
        self._init_gateway(max_tokens=max_tokens, retry_max_tokens=retry_max_tokens)

    def complete(self, messages: list) -> object:
        """One logical completion through the shared choke point."""
        return self._chat_completion_create(messages)


@dataclass(frozen=True)
class SlidesResult:
    """One successful slides run: the validated spec plus cost stats.

    Token fields are None when the gateway did not report usage (honest
    unknown, never a fabricated 0). ``attempts`` is 1 on the happy path, 2
    when the validation-feedback retry fired.
    """

    spec: SlidesSpec
    raw_text: str
    attempts: int
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    reasoning_tokens: int | None = None
    total_tokens: int | None = None
    llm_calls: int = 0
    wall_time_s: float = 0.0


def _build_prompt(
    note_text: str,
    title: str,
    frame_refs: list[str],
    *,
    vision: bool = False,
) -> str:
    title_block = title if title else "（未提供标题：请根据笔记内容自拟一个简洁的标题页标题）"
    if frame_refs:
        frames_list = "\n".join(frame_refs)
        # Copy-fidelity anchor: show two exact entries the model may use
        # verbatim (live WP-7 probing: without this the model invents
        # plausible frame names instead of copying list entries).
        example = (
            f"（示例：列表中若含 {frame_refs[0]}，image 字段就写 \"{frame_refs[0]}\"，"
            f"含 frames/ 前缀、逐字一致；若含 {frame_refs[-1]}，就写 \"{frame_refs[-1]}\"。）\n"
        )
    else:
        frames_list = "无（纯音频内容；所有幻灯片的 image 必须为 null）"
        example = ""
    # Vision (2027-01-01): when the candidate frames ride along as image
    # blocks, tell the model to pick by picture CONTENT — the timestamp-only
    # pick was the pre-vision behavior (the frame timeline block still helps).
    vision_note = ""
    if vision and frame_refs:
        vision_note = (
            "\n【候选帧图片（随本次调用附上）】\n"
            "已按【可用帧文件列表】的顺序附上候选关键帧图片（每张图前有标注其路径与"
            "时间点的文本行）。选图必须依据画面内容：image 字段所选帧的画面内容要与"
            "该页幻灯片的主题相关（例如讲 UI 界面的页配展示界面的帧），"
            "不要只按时间戳猜测。\n"
        )
    return _SLIDES_PROMPT_TEMPLATE.format(
        title_block=title_block,
        frames_list=frames_list,
        frame_timeline=_frame_timeline_text(frame_refs),
        note_text=note_text,
        image_example=example,
        vision_note=vision_note,
    )


def _load_frame_images(gen_dir: Path, frame_refs: list[str]) -> list[tuple[str, str]]:
    """(label, data_uri) pairs for the candidate frames (best-effort).

    Missing/undecodable frames are skipped — the prompt keeps their paths in
    the list (validation unchanged), they just don't get a picture block.
    """
    images: list[tuple[str, str]] = []
    for ref in frame_refs:
        path = Path(gen_dir) / ref
        if not path.is_file():
            continue
        uri = embed_frame_data_uri(str(path))
        if uri is None:
            continue
        seconds = _filename_seconds(PurePosixPath(ref).name)
        label = (
            f"候选帧 [{_fmt_ts(seconds)}] {ref}"
            if seconds is not None
            else f"候选帧 {ref}"
        )
        images.append((label, uri))
    return images


def _messages_for_retry(
    previous: str,
    errors: list[str],
    images: list[tuple[str, str]] | None = None,
) -> list[dict]:
    numbered = "\n".join(f"{i}. {err}" for i, err in enumerate(errors, start=1))
    content = _SLIDES_RETRY_TEMPLATE.format(
        errors=numbered, previous=previous
    )
    # Re-attach the candidate frames: the retry picks from the same pictures
    # the first call saw (vision consistency across attempts).
    if images:
        return [multimodal_user_message(content, images)]
    return [{"role": "user", "content": content}]


def generate_slides(
    cfg: JobConfig,
    note_path: Path,
    frames_meta: dict | None,
    cancel_event: threading.Event | None = None,
    *,
    title: str = "",
) -> SlidesResult:
    """Generate one job's slides.json plan (validated).

    ``note_path`` is ``gen/note.md`` (missing/empty -> ``note_missing``).
    ``frames_meta`` is the FRAMES artifact meta dict or None for audio-only
    jobs. ONE un-chunked gateway call: the kickoff bar is that the gateway
    n_ctx fits any corpus transcript, so no chunk+merge machinery here.
    Cancellation is checked at the facade boundaries (an in-flight completion
    runs to finish — the documented cooperative semantics).
    """
    check_cancel(cancel_event)
    if cfg.llm is None:
        raise LLMNotConfiguredError(
            "LLM 网关未配置：需要 VNS_LLM_BASE_URL 与 VNS_LLM_API_KEY"
        )
    note_text = _load_note_text(note_path)
    frame_refs = cap_frame_refs(available_frame_refs(frames_meta, cfg.gen_dir))

    provider = OpenAICompatibleProvider(
        api_key=cfg.llm.api_key,
        base_url=cfg.llm.base_url,
        proxy_url=cfg.proxy_url,
    )
    gpt = _SlidesGPT(client=provider.get_client, model=cfg.llm.model)

    # Vision: attach the candidate frames so the model picks image slides by
    # picture CONTENT, not by timestamp alone. An empty list (vision off /
    # no frames / all frames unreadable) keeps the call text-only.
    frame_images: list[tuple[str, str]] = []
    if cfg.llm.vision and frame_refs:
        frame_images = _load_frame_images(cfg.gen_dir, frame_refs)
    prompt = _build_prompt(note_text, title, frame_refs, vision=bool(frame_images))
    started = time.monotonic()
    if frame_images:
        messages = [multimodal_user_message(prompt, frame_images)]
    else:
        messages = [{"role": "user", "content": prompt}]
    response = gpt.complete(messages)
    raw_text = GatewayChokePoint._content_or_none(response) or ""
    check_cancel(cancel_event)

    spec, errors = validate_slides_text(raw_text, frame_refs)
    attempts = 1
    if spec is None:
        # ONE retry with the specific validation errors fed back (kickoff #2).
        logger.warning(
            "slides.json 校验失败（%s），带错误反馈重试一次", "; ".join(errors[:5])
        )
        check_cancel(cancel_event)
        messages = _messages_for_retry(raw_text, errors, frame_images)
        response = gpt.complete(messages)
        raw_text = GatewayChokePoint._content_or_none(response) or ""
        attempts = 2
        spec, errors = validate_slides_text(raw_text, frame_refs)
        if spec is None:
            raise SlidesInvalidError(
                "slides.json 连续两次校验失败：" + "; ".join(errors[:8])
            )
    check_cancel(cancel_event)
    wall_time_s = time.monotonic() - started

    return SlidesResult(
        spec=spec,
        raw_text=raw_text,
        attempts=attempts,
        prompt_tokens=gpt.prompt_tokens if gpt.usage_reported else None,
        completion_tokens=gpt.completion_tokens if gpt.usage_reported else None,
        reasoning_tokens=gpt.reasoning_tokens if gpt.usage_reported else None,
        total_tokens=gpt.total_tokens if gpt.usage_reported else None,
        llm_calls=gpt.llm_calls,
        wall_time_s=wall_time_s,
    )
