"""Note-generation facade (WP-6): transcript (+ frame timeline) -> Markdown note.

SITE facade — not vendored. It composes the vendored GPT stack
(``engine.vendor.gpt``) into the site's structured-note contract:

    # 标题 / ## 简介 / ## 分章节要点(带时间戳) / ## 金句引用(带时间戳)
    / ## 关键帧时间线

What the vendored code provides (unchanged): request_chunker split+merge for
long transcripts, outline injection for heading consistency across chunks,
transient-error retry with backoff, temperature-unsupported fallback, and
cancel_event checks at every chunk / merge-group boundary (verified in
``UniversalGPT.summarize`` / ``_merge_partials``). An in-flight chat
completion cannot be interrupted (sync OpenAI client), so cancellation is
boundary-only — the documented cooperative semantics (plan §6).

What this facade adds on top (subclass + post-processing, no vendor edits):

- The structured-note prompt (vendor ``prompt.py`` is the BiliNote-style
  free-form prompt; the site contract is the section list above, in Chinese).
- Reasoning-model budget handling: the gateway model emits
  ``reasoning_content``; when reasoning exhausts ``max_tokens``,
  ``message.content`` is null (``finish_reason=length``). Null/empty content
  is a RETRYABLE failure: retry once with a larger budget, then fail with
  the stable code ``llm_empty_content``. Empty content is never success.
- Checkpoints disabled (``checkpoint_dir=None``): the stage's own
  ``gen/note.md`` marker is the single resume mechanism — no second source
  of truth for progress.
- Frames are TEXT-ONLY (the model receives no images): the FRAMES artifact
  meta's filenames carry ``mm:ss`` timestamps (``engine.frames`` naming
  convention); the timeline block is injected as text context, and the final
  note is guaranteed to carry a ``## 关键帧时间线`` section (system-appended
  when the model skipped it). Audio-only jobs (no FRAMES artifact) get the
  deterministic "无" line.
- Gateway usage (prompt/completion/reasoning/total tokens, call count, wall
  time) accumulated into :class:`NoteResult` — the WP-7 quota-pricing
  baseline.

Errors: :class:`LLMNotConfiguredError` (``llm_not_configured``),
:class:`LLMEmptyContentError` (``llm_empty_content``), plus ``EngineError``
codes ``transcript_missing`` / ``transcript_invalid`` / ``transcript_empty``.
The runner maps ``code`` onto ``jobs.error_code``; ``TaskCancelledError``
stays quiet (the API owns CANCELLED).
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from engine.config import JobConfig
from engine.errors import EngineError
from engine.frames import _filename_seconds
from engine.vendor.exceptions.task import check_cancel
from engine.vendor.gpt.provider.OpenAI_compatible_provider import (
    OpenAICompatibleProvider,
)
from engine.vendor.gpt.universal_gpt import UniversalGPT
from engine.vendor.models.gpt_model import GPTSource

logger = logging.getLogger(__name__)

# Completion-token budgets for the reasoning model. The gateway model thinks
# in reasoning_content before writing; a small budget gets exhausted by
# reasoning and yields null content (finish_reason=length). First attempt is
# generous; the single retry doubles it. n_ctx on the operator gateway is
# 524288, so prompt+output headroom is not a concern.
DEFAULT_MAX_TOKENS = 8192
RETRY_MAX_TOKENS = 16384


class NoteError(EngineError):
    """Base class for note-stage failures with stable codes."""

    code = "note_error"


class LLMNotConfiguredError(NoteError):
    """JobConfig.llm is None (VNS_LLM_BASE_URL / VNS_LLM_API_KEY missing).

    Stable code: ``llm_not_configured`` — a configuration failure the runner
    records on the job, not a crash.
    """

    code = "llm_not_configured"


class LLMEmptyContentError(NoteError):
    """The model returned null/empty content twice (budget exhausted by
    reasoning), even after the larger-budget retry.

    Stable code: ``llm_empty_content``. Never raised for a real answer.
    """

    code = "llm_empty_content"


@dataclass(frozen=True)
class NoteResult:
    """One successful note run: the markdown plus its cost/wall-time stats.

    Token fields are None when the gateway did not report usage (honest
    unknown, never a fabricated 0). ``completion_tokens`` includes the
    gateway's ``reasoning_tokens`` (they are billed together); the split is
    kept separately for the cost baseline.
    """

    markdown: str
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    reasoning_tokens: int | None = None
    total_tokens: int | None = None
    llm_calls: int = 0
    wall_time_s: float = 0.0


# --------------------------------------------------------------------------
# Prompt composition (adapted from engine/vendor/gpt/prompt.py BASE_PROMPT /
# MERGE_PROMPT into the site's structured-note contract).
# --------------------------------------------------------------------------

_NOTE_PROMPT_TEMPLATE = """你是一名专业的视频笔记整理助手。
请根据视频转录内容，整理出一篇结构化的中文 Markdown 笔记。

语言要求：
- 笔记正文使用**中文**；专有名词、技术术语、品牌名称和人名适当保留**英文**原文。
{title_block}
【输出结构】必须严格按以下顺序与层级输出；仅返回 Markdown 正文，不要用 ``` 代码块包裹：

# 标题
{title_instruction}

## 简介
用 3-5 句话概括视频主题、主要内容与结论。

## 分章节要点
按视频内容顺序划分章节。每个章节用三级标题并标注该章节起始时间戳：

### [mm:ss] 章节标题

（视频超过 1 小时时时间戳写作 [h:mm:ss]；时间戳取该章节第一条转写分段的开始时间。）
章节要点要求：
- 保留关键事实、数据、示例、结论与建议，信息尽可能完整；
- 省略广告、寒暄、填充词等无关内容；
- 数学公式必须保留，并以 LaTeX 语法呈现。

## 金句引用
摘录 3-8 条最有信息量或代表性的原话（必须逐字来自转写稿），每条格式：

> 「原话」 —— [mm:ss]

（时间戳取该句话所在转写分段的开始时间。）

{frame_block}
【硬性约束】
1. 只使用下方转写稿中实际出现的内容；禁止编造事实、数字、引语或时间戳。
2. 所有 [mm:ss] / [h:mm:ss] 时间戳必须来自转写分段的开始时间。
3. 仅返回 Markdown 正文，不要代码块包裹。

视频分段（格式：开始时间 - 内容）：

---
{segment_text}
---
"""

_OUTLINE_BLOCK = """

===== 已生成的章节大纲 =====
这是同一视频更早部分的笔记中已经出现的章节标题：
{outline}
===== 大纲结束 =====
你的内容请沿用统一的标题风格：不要重复创建相同或同义的章节标题；新内容属于已有章节时并入该章节（可作子节），只有讨论全新主题时才新增章节；保持标题层级一致。「简介」「金句引用」「关键帧时间线」章节每个片段都可以输出，合并阶段会去重。"""

_MERGE_PROMPT = """你将收到多个来自同一视频的 Markdown 笔记片段
（同一篇结构化笔记的不同部分），请合并成一份完整笔记：
- 只做合并与去重，不要发明新内容，禁止编造时间戳或引语
- 保持标题层级与 Markdown 结构：# 标题 / ## 简介 / ## 分章节要点 / ## 金句引用 / ## 关键帧时间线
- 相同或同义主题的章节合并为一个，保留最早出现的标题；
  同一主题分散在多个片段中的内容按时间顺序组织到同一章节下
- 保留所有 [mm:ss] / [h:mm:ss] 时间戳标记
- 「简介」保留信息最全的一份；「金句引用」汇总各片段引语并去重（保留时间戳）；
  「关键帧时间线」只保留一份完整列表
- 保持中文输出，专有名词保留英文
- 不要使用代码块包裹输出"""

_FRAME_BLOCK_NONE = (
    "【关键帧信息】\n"
    "本视频未提取到关键帧（纯音频内容）。你必须在笔记末尾输出「## 关键帧时间线」"
    "章节，内容写：无（纯音频内容，未提取关键帧）。"
)

_TIMELINE_HEADING_RE = re.compile(r"(?m)^#{1,6}[^\n]*关键帧时间线")


def _fmt_ts(seconds: float) -> str:
    """Display timestamp: MM:SS under an hour, HH:MM:SS above (vendor style)."""
    total = int(seconds)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _frame_timestamps(frames_meta: dict | None) -> list[float]:
    """Frame seconds parsed from the FRAMES artifact meta filenames.

    The meta's ``frames`` entries are absolute paths named ``frame_{mm}_{ss}
    .jpg`` (engine.frames convention — parsed with the same helper so the
    convention stays single-sourced). Unparseable names are skipped; the
    result is sorted and deduplicated.
    """
    if not frames_meta:
        return []
    frames = frames_meta.get("frames")
    if not isinstance(frames, list):
        return []
    seconds: list[float] = []
    for path in frames:
        if not isinstance(path, str):
            continue
        parsed = _filename_seconds(Path(path).name)
        if parsed is not None:
            seconds.append(parsed)
    return sorted(set(seconds))


def _frame_count(frames_meta: dict | None, seconds: list[float]) -> int:
    """Reported count from the meta when present, else the parsed count."""
    if frames_meta:
        count = frames_meta.get("count")
        if isinstance(count, int) and count > 0:
            return count
    return len(seconds)


def _build_frame_block(frames_meta: dict | None) -> str:
    """Text-only frame context injected into every chunk's prompt."""
    seconds = _frame_timestamps(frames_meta)
    if not seconds:
        return _FRAME_BLOCK_NONE
    count = _frame_count(frames_meta, seconds)
    lines = "\n".join(f"- [{_fmt_ts(s)}]" for s in seconds)
    return (
        "【关键帧信息】（纯文字：不会向模型发送任何截图）\n"
        f"视频共提取 {count} 张关键帧，时间点如下：\n{lines}\n"
        "你必须在笔记末尾输出「## 关键帧时间线」章节：逐行列出以上全部时间点，"
        "格式 `- [mm:ss]`；不得增删时间点，不得编造。"
    )


def _strip_code_fence(markdown: str) -> str:
    """Remove an outer ``` fence the model wrapped the whole note in.

    The prompt forbids code fences; a reasoning model occasionally adds one
    anyway. Stripping it keeps the artifact renderable as Markdown.
    """
    text = markdown.strip()
    if not text.startswith("```"):
        return text
    body = text.split("\n", 1)[1] if "\n" in text else ""
    if body.rstrip().endswith("```"):
        body = body.rstrip()[:-3]
    return body.strip()


def _ensure_timeline_section(markdown: str, frames_meta: dict | None) -> str:
    """Guarantee the 关键帧时间线 section exists in the final note.

    When the model emitted the heading, its content stands (it had the exact
    timestamp list). When it skipped the section — or for audio-only jobs
    with no FRAMES artifact — the canonical section is appended
    deterministically, so the section is never missing and never invented.
    """
    if _TIMELINE_HEADING_RE.search(markdown):
        return markdown.rstrip() + "\n"
    seconds = _frame_timestamps(frames_meta)
    if seconds:
        count = _frame_count(frames_meta, seconds)
        lines = "\n".join(f"- [{_fmt_ts(s)}]" for s in seconds)
        section = f"## 关键帧时间线\n\n共 {count} 张关键帧：\n\n{lines}\n"
    else:
        section = "## 关键帧时间线\n\n无（纯音频内容，未提取关键帧）\n"
    return markdown.rstrip() + "\n\n" + section


def _load_segments(transcript_path: Path) -> list[dict]:
    """Read gen/transcript.json into segment dicts, with stable error codes."""
    try:
        data = json.loads(Path(transcript_path).read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise EngineError(
            f"transcript not found: {transcript_path}", code="transcript_missing"
        ) from exc
    except (OSError, ValueError) as exc:
        raise EngineError(
            f"transcript unreadable or corrupt: {exc}", code="transcript_invalid"
        ) from exc
    if not isinstance(data, dict) or not isinstance(data.get("segments"), list):
        raise EngineError(
            "transcript.json is not a JSON object with a segments list",
            code="transcript_invalid",
        )
    segments = data["segments"]
    if not segments:
        raise EngineError(
            "transcript has no segments; nothing to summarize", code="transcript_empty"
        )
    return segments


class _NoteGPT(UniversalGPT):
    """UniversalGPT specialised for the structured-note contract.

    Overrides are deliberately narrow — chunking, merge loop, outline
    injection, retry/backoff and boundary cancellation all stay vendored:

    - ``create_messages`` / ``_build_merge_messages``: the site prompt pair.
    - ``_do_create``: adds the explicit ``max_tokens`` budget (the vendored
      call sends none, leaving reasoning models to exhaust the server
      default) while keeping the temperature-unsupported fallback.
    - ``_chat_completion_create``: the single choke point for every LLM
      call (chunk AND merge). Adds the null-content retry-once-with-larger-
      budget rule and accumulates gateway usage.
    - checkpoint_dir is forced to None: ``gen/note.md`` is the resume marker.
    """

    def __init__(
        self,
        client,
        model: str,
        *,
        frame_block: str,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        retry_max_tokens: int = RETRY_MAX_TOKENS,
        **kwargs,
    ):
        kwargs.pop("checkpoint_dir", None)  # forced off by this facade
        super().__init__(client, model, checkpoint_dir=None, **kwargs)
        self._frame_block = frame_block
        self._max_tokens = max_tokens
        self._retry_max_tokens = retry_max_tokens
        self._budget = max_tokens
        # Usage accumulation across every call (chunk + merge + retries).
        self.usage_reported = False
        self.llm_calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.reasoning_tokens = 0
        self.total_tokens = 0

    def create_messages(self, segments, **kwargs):
        title = kwargs.get("title") or ""
        title_block = f"\n视频标题：\n{title}\n" if title else ""
        title_instruction = (
            "（使用给定的视频标题作为 H1。）"
            if title
            else "（H1 一级标题：基于转写内容自拟一个准确概括视频的标题。）"
        )
        content = _NOTE_PROMPT_TEMPLATE.format(
            title_block=title_block,
            title_instruction=title_instruction,
            frame_block=self._frame_block,
            segment_text=self._build_segment_text(segments),
        )
        outline = kwargs.get("outline")
        if outline:
            content += _OUTLINE_BLOCK.format(outline=outline)
        # String content (not a multimodal array): the gateway model is
        # text-only and non-multimodal endpoints reject array content
        # (vendored issue #282 semantics).
        return [{"role": "user", "content": content}]

    def _build_merge_messages(self, partials: list) -> list:
        merge_text = _MERGE_PROMPT + "\n\n" + "\n\n---\n\n".join(partials)
        return [{"role": "user", "content": merge_text}]

    def _do_create(self, messages: list):
        """Vendored temperature-fallback, plus the explicit max_tokens budget."""
        try:
            return self.client.chat.completions.create(
                model=self.model,
                messages=messages,
                temperature=self.temperature,
                max_tokens=self._budget,
            )
        except Exception as exc:
            if self._is_temperature_unsupported_error(exc):
                logger.warning(
                    "模型 %s 不支持自定义 temperature，改用默认值重试", self.model
                )
                return self.client.chat.completions.create(
                    model=self.model,
                    messages=messages,
                    max_tokens=self._budget,
                )
            raise

    def _chat_completion_create(self, messages: list):
        """Vendored transient-retry loop, wrapping the empty-content rule."""
        for attempt in range(self._max_retry_attempts):
            try:
                return self._create_nonempty(messages)
            except Exception as exc:
                if (
                    attempt == self._max_retry_attempts - 1
                    or not self._is_retryable_error(exc)
                ):
                    raise
                sleep_seconds = self._retry_base_backoff * (2**attempt)
                time.sleep(sleep_seconds)

    def _create_nonempty(self, messages: list):
        """One logical completion: budget attempt, then ONE larger retry.

        Null/empty content (reasoning exhausted ``max_tokens``,
        finish_reason=length) is a retryable failure — retry once with the
        larger budget, then fail with ``llm_empty_content``. Never returns an
        empty-content response.
        """
        self._budget = self._max_tokens
        response = self._call_and_record(messages)
        if self._content_or_none(response):
            return response
        logger.warning(
            "模型 content 为空（finish_reason=%s；推理可能耗尽了 max_tokens=%d "
            "预算），以更大预算 %d 重试一次",
            self._finish_reason(response),
            self._max_tokens,
            self._retry_max_tokens,
        )
        self._budget = self._retry_max_tokens
        response = self._call_and_record(messages)
        if self._content_or_none(response):
            return response
        raise LLMEmptyContentError(
            f"模型连续返回空 content（finish_reason="
            f"{self._finish_reason(response)}；预算 {self._max_tokens}->"
            f"{self._retry_max_tokens} 均被推理耗尽）"
        )

    def _call_and_record(self, messages: list):
        response = self._do_create(messages)
        self.llm_calls += 1
        usage = getattr(response, "usage", None)
        if usage is None:
            return response
        self.usage_reported = True
        self.prompt_tokens += getattr(usage, "prompt_tokens", None) or 0
        self.completion_tokens += getattr(usage, "completion_tokens", None) or 0
        self.total_tokens += getattr(usage, "total_tokens", None) or 0
        details = getattr(usage, "completion_tokens_details", None)
        reasoning = (
            getattr(details, "reasoning_tokens", None) if details is not None else None
        )
        if reasoning:
            self.reasoning_tokens += reasoning
        return response

    @staticmethod
    def _content_or_none(response) -> str | None:
        """Stripped first-choice content, or None when absent/empty.

        A response with no choices at all also counts as "no usable content"
        here: the larger-budget retry is cheap insurance, and the terminal
        error names finish_reason instead of crashing on IndexError.
        """
        choices = getattr(response, "choices", None)
        if not choices:
            return None
        message = getattr(choices[0], "message", None)
        content = getattr(message, "content", None) if message is not None else None
        if isinstance(content, str) and content.strip():
            return content.strip()
        return None

    @staticmethod
    def _finish_reason(response) -> str:
        choices = getattr(response, "choices", None)
        if not choices:
            return "?"
        return str(getattr(choices[0], "finish_reason", "?"))


def generate_note(
    cfg: JobConfig,
    transcript_path: Path,
    frames_meta: dict | None,
    cancel_event: threading.Event | None = None,
    *,
    title: str = "",
) -> NoteResult:
    """Generate one job's structured Markdown note.

    ``transcript_path`` is ``gen/transcript.json`` (segments
    ``[{start, end, text}]``). ``frames_meta`` is the FRAMES artifact's meta
    dict (``{"frames": [...paths...], "count": N}``) or None for audio-only
    jobs. ``title`` is the job title when known; the model then titles the
    note from content otherwise.

    Long transcripts go through the vendored request_chunker split+merge;
    cancellation is honored at chunk/merge-group boundaries (vendored
    semantics) — an in-flight completion runs to finish or timeout.
    """
    check_cancel(cancel_event)
    if cfg.llm is None:
        raise LLMNotConfiguredError(
            "LLM 网关未配置：需要 VNS_LLM_BASE_URL 与 VNS_LLM_API_KEY"
        )
    segments = _load_segments(transcript_path)
    frame_block = _build_frame_block(frames_meta)

    provider = OpenAICompatibleProvider(
        api_key=cfg.llm.api_key,
        base_url=cfg.llm.base_url,
        proxy_url=cfg.proxy_url,
    )
    gpt = _NoteGPT(
        client=provider.get_client,
        model=cfg.llm.model,
        frame_block=frame_block,
    )
    source = GPTSource(segment=segments, title=title, tags="")

    started = time.monotonic()
    markdown = gpt.summarize(source, cancel_event=cancel_event)
    wall_time_s = time.monotonic() - started

    markdown = _ensure_timeline_section(_strip_code_fence(markdown), frames_meta)
    check_cancel(cancel_event)

    return NoteResult(
        markdown=markdown,
        prompt_tokens=gpt.prompt_tokens if gpt.usage_reported else None,
        completion_tokens=gpt.completion_tokens if gpt.usage_reported else None,
        reasoning_tokens=gpt.reasoning_tokens if gpt.usage_reported else None,
        total_tokens=gpt.total_tokens if gpt.usage_reported else None,
        llm_calls=gpt.llm_calls,
        wall_time_s=wall_time_s,
    )
