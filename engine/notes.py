"""Note-generation facade (WP-6): transcript (+ frame timeline) -> Markdown note.

SITE facade — not vendored. It composes the vendored GPT stack
(``engine.vendor.gpt``) into the site's note contract — the operator's
TEACHING-EXPERT prompt (2027-01-01): knowledge-point extraction, logical
organization, key-term emphasis, examples, section summaries, and TABLES
for comparative content — plus the pipeline glue: video title, keyframe
timeline section, ``{frame:...}`` illustration markers, and the
anti-fabrication constraints.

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
  This plumbing (plus usage accumulation) was extracted into the shared
  :mod:`engine.llm_base` choke point in WP-7 — the slides facade uses the
  same machinery; ``DEFAULT_MAX_TOKENS``/``RETRY_MAX_TOKENS`` are re-exported
  here for continuity.
- Checkpoints disabled (``checkpoint_dir=None``): the stage's own
  ``gen/note.md`` marker is the single resume mechanism — no second source
  of truth for progress.
- Frames: the FRAMES artifact meta's filenames carry ``mm:ss`` timestamps
  (``engine.frames`` naming convention); the timeline block is injected as
  text context, and the final note is guaranteed to carry a
  ``## 关键帧时间线`` section (system-appended when the model skipped it).
  Audio-only jobs (no FRAMES artifact) get the deterministic "无" line.
  Vision (2027-01-01, ``LLMConfig.vision``): each chunk's prompt additionally
  carries the keyframes near its time range as image blocks, and the model
  places ``{frame:MM:SS}}`` markers where a frame matches a section's
  content — ``_illustrate_note`` resolves them to inline images. Without
  markers (vision off, gateway degradation, or a model that placed none)
  the mechanical cover+gallery illustration applies.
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
from engine.errors import (
    EngineError,
    LLMNotConfiguredError,
)
from engine.frames import _filename_seconds, embed_frame_data_uri
from engine.llm_base import (
    DEFAULT_MAX_TOKENS,
    RETRY_MAX_TOKENS,
    GatewayChokePoint,
    chunk_budget,
    multimodal_user_message,
)
from engine.vendor.exceptions.task import check_cancel
from engine.vendor.gpt.provider.OpenAI_compatible_provider import (
    OpenAICompatibleProvider,
)
from engine.vendor.gpt.universal_gpt import UniversalGPT
from engine.vendor.models.gpt_model import GPTSource

logger = logging.getLogger(__name__)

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

# The operator's verbatim teaching-expert prompt (2027-01-01) — the table
# example's ``{{x: ...}}`` double braces are .format() escapes that render
# to single braces in the final prompt. Pipeline glue around it: title,
# keyframe block, anti-fabrication constraints, transcript payload. Marker
# instructions ride via _VISION_MARKER_BLOCK (appended when frames attach).
_NOTE_PROMPT_TEMPLATE = """你是一位经验丰富的教学专家，擅长将老师的口播内容转化为结构化的学习笔记。
请根据以下老师的口播文稿，生成一份详细的学习笔记，要求：
知识点提取：提取所有重要的知识点
结构化组织：按照逻辑顺序组织内容
详细解释：每个知识点都要有清晰易懂的解释
重点标注：标注重要概念、关键术语
示例说明：如果有例子，要详细说明
总结归纳：在适当位置添加小结
表格展示：对于对比性、分类性或总结性的内容，使用表格形式展示
请以 Markdown 格式输出，使用标题、列表、加粗、表格等格式让笔记更易读。
特别提醒：
当内容涉及对比、分类、属性总结时，请使用表格格式
表格格式示例：
| 项目 | 说明 | 示例 |
|------|------|------|
| 语法 | 定义 | 代码 |
| 列表推导式 | 简洁创建列表 | [x for x in range(10)] |
| 字典推导式 | 简洁创建字典 | {{x: x**2 for x in range(5)}} |

语言要求：笔记正文使用**中文**；专有名词、技术术语、品牌名称和人名适当保留**英文**原文。
{title_block}
【补充要求】
1. {title_instruction}
2. 为章节/知识点标注视频时间点 [mm:ss]（取相关转写分段的开始时间；
   超过 1 小时写作 [h:mm:ss]），便于回看定位。
3. 数学公式必须保留，并以 LaTeX 语法呈现。

{frame_block}
【硬性约束】
1. 只使用下方口播文稿中实际出现的内容；禁止编造事实、数字、引语或时间戳。
2. 所有 [mm:ss] / [h:mm:ss] 时间戳必须来自转写分段的开始时间。
3. 仅返回 Markdown 正文，不要用 ``` 代码块包裹。

老师的口播文稿:

---
{segment_text}
---
"""

_OUTLINE_BLOCK = """

===== 已生成的章节大纲 =====
这是同一视频更早部分的笔记中已经出现的章节标题：
{outline}
===== 大纲结束 =====
你的内容请沿用统一的标题风格：不要重复创建相同或同义的章节标题；新内容属于已有章节时并入该章节（可作子节），只有讨论全新主题时才新增章节；保持标题层级一致。「关键帧时间线」章节每个片段都可以输出，合并阶段会去重。"""

_MERGE_PROMPT = """你将收到多个来自同一视频的 Markdown 学习笔记片段
（同一篇学习笔记的不同部分），请合并成一份完整笔记：
- 只做合并与去重，不要发明新内容，禁止编造时间戳或引语
- 相同或同义的知识点/章节合并为一个，保留最早出现的标题；
  同一主题分散在多个片段中的内容按逻辑顺序组织到同一章节下
- 表格保持表格格式（合并时去重行，不破坏表格结构）
- 保留所有 [mm:ss] / [h:mm:ss] 时间戳标记
- 原样保留 {frame:MM:SS} 图片标记行（不要改写、翻译或删除；插图位置由标记决定）
- 各片段的小结保留；「关键帧时间线」章节只保留一份完整列表
- 保持中文输出，专有名词保留英文
- 不要使用代码块包裹输出"""

_FRAME_BLOCK_NONE = (
    "【关键帧信息】\n"
    "本视频未提取到关键帧（纯音频内容）。你必须在笔记末尾输出「## 关键帧时间线」"
    "章节，内容写：无（纯音频内容，未提取关键帧）。"
)

# Appended to a chunk's prompt ONLY when keyframe images actually ride along
# (appended post-format: single braces are literal — _MERGE_PROMPT-style).
_VISION_MARKER_BLOCK = """
【关键帧图片（随本次调用附上）】
每张图片前有标注 [MM:SS] 与文件名的文本行。当某张图片的画面内容与某章节的内容直接相关时，
在该章节的要点之后单独一行输出：
{frame:MM:SS}
（时间戳必须是随附图片标注中存在的时间；标记只用于定位插图——笔记正文内容只能来自转写稿，
禁止把画面内容当作事实写进正文。没有相关图片的章节不要输出任何标记。）"""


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


def _build_frame_block(frames_meta: dict | None, *, vision: bool = False) -> str:
    """Frame context injected into every chunk's prompt.

    vision=True only drops the "no screenshots are sent" claim — the chunks
    MAY carry image blocks (see _NoteGPT._chunk_frame_images). The marker
    instructions live in _VISION_MARKER_BLOCK, appended per chunk only when
    images actually ride along, so a frame-less chunk never promises images.
    """
    seconds = _frame_timestamps(frames_meta)
    if not seconds:
        return _FRAME_BLOCK_NONE
    count = _frame_count(frames_meta, seconds)
    lines = "\n".join(f"- [{_fmt_ts(s)}]" for s in seconds)
    header = (
        "【关键帧信息】"
        if vision
        else "【关键帧信息】（纯文字：不会向模型发送任何截图）"
    )
    return (
        f"{header}\n"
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


# --- illustrated notes (2027-01-01, user request: 图文 not 纯文字) -----------
#
# Keyframes are embedded as base64 data URIs so note.md is SELF-CONTAINED:
# the app renders it directly (react-markdown, no URL rewriting) and the
# exported .md keeps its images anywhere. Frames are downscaled to
# EMBED_FRAME_WIDTH and the count is capped by even subsample — a 56-frame
# job would otherwise add ~8MB of 1080p JPEGs to the note.
#
# Best-effort by contract: a missing frame or an ffmpeg failure skips that
# image; with no usable frames the markdown passes through untouched. Note
# generation must never fail because of illustration.

EMBED_FRAME_WIDTH = 640
EMBED_FRAME_JPEG_Q = 5
EMBED_FRAME_CAP = 24
_GALLERY_HEADING = "## 关键帧图集"
_FRAME_FILENAME_RE = re.compile(r"frame_(\d+)_(\d+)\.jpe?g$", re.IGNORECASE)


def _select_embed_frames(paths: list[str], cap: int = EMBED_FRAME_CAP) -> list[str]:
    """Evenly subsample frame paths down to the embed cap (temporal spread).

    Linear interpolation over the index range: the first AND last frames are
    always kept; near-duplicate picks (possible when cap is close to the
    count) are dropped.
    """
    if len(paths) <= cap:
        return list(paths)
    last = len(paths) - 1
    seen: set[int] = set()
    out: list[str] = []
    for i in range(cap):
        idx = round(i * last / (cap - 1))
        if idx not in seen:
            seen.add(idx)
            out.append(paths[idx])
    return out


def _frame_timestamp_label(path: str) -> str:
    """MM:SS from the frames-stage filename (frame_MM_SS.jpg); "" if unparseable."""
    m = _FRAME_FILENAME_RE.search(path)
    if not m:
        return ""
    return f"{int(m.group(1)):02d}:{int(m.group(2)):02d}"


# Marker syntax accepted from the model: one OR two braces on either side.
# Live evidence (2027-01-01, job 17e2fce4): the model followed the prompt's
# single-brace example exactly and emitted {frame:00:00} — a strict
# {{frame:...}} regex resolved nothing. Brace-count leniency is the cheap
# robustness here (a miss = literal marker text leaking into the note).
_FRAME_MARKER_RE = re.compile(r"\{{1,2}frame:(\d{1,3}):(\d{2})\}{1,2}")


def _resolve_frame_markers(markdown: str, frames_meta: dict | None) -> tuple[str, int]:
    """Replace ``{frame:MM:SS}`` markers with embedded images.

    The vision-enabled note model places markers where a keyframe matches a
    section's content; this resolves them to data URIs (same downscale
    contract as the gallery). Markers with no matching frame — or frames
    that fail to embed — are REMOVED, never left as raw text; duplicate
    timestamps embed once. Returns (markdown, embedded_count); 0 embedded
    means the caller falls back to the mechanical cover+gallery.
    """
    if not _FRAME_MARKER_RE.search(markdown):
        return markdown, 0
    frames = frames_meta.get("frames") if frames_meta else None
    if not isinstance(frames, list):
        return markdown, 0
    by_seconds: dict[int, str] = {}
    for p in frames:
        if isinstance(p, str) and p:
            seconds = _filename_seconds(Path(p).name)
            if seconds is not None:
                by_seconds.setdefault(int(seconds), p)
    embedded = 0
    seen: set[int] = set()

    def _sub(match: re.Match) -> str:
        nonlocal embedded
        seconds = int(match.group(1)) * 60 + int(match.group(2))
        path = by_seconds.get(seconds)
        if path is None or seconds in seen:
            return ""  # unknown timestamp / duplicate: drop silently
        uri = _embed_frame_data_uri(path)
        if uri is None:
            logger.warning("illustrated note: marker frame failed to embed: %s", path)
            return ""
        seen.add(seconds)
        embedded += 1
        return f"![关键帧 {_frame_timestamp_label(path)}]({uri})"

    result = _FRAME_MARKER_RE.sub(_sub, markdown)
    # Whole-line markers leave blank lines when dropped; tidy them up.
    result = re.sub(r"\n{3,}", "\n\n", result)
    return result, embedded


def _segment_window(segments) -> tuple[float, float] | None:
    """(start, end) seconds covered by a chunk's segments, or None.

    Segments arrive as TranscriptSegment objects (vendored) or dicts; a
    chunk with any unparseable timing returns None (the caller then caps
    the frame count over all frames instead of windowing).
    """
    starts: list[float] = []
    ends: list[float] = []
    for seg in segments:
        start = seg.get("start") if isinstance(seg, dict) else getattr(seg, "start", None)
        end = seg.get("end") if isinstance(seg, dict) else getattr(seg, "end", None)
        if not isinstance(start, (int, float)) or not isinstance(end, (int, float)):
            return None
        starts.append(float(start))
        ends.append(float(end))
    if not starts:
        return None
    return min(starts), max(ends)


def _embed_frame_data_uri(src: str) -> str | None:
    """Downscale one frame and return its base64 data URI (None on failure).

    Delegates to engine.frames.embed_frame_data_uri (shared with the slides
    stage). Kept as a module-level name: tests monkeypatch it.
    """
    return embed_frame_data_uri(src, width=EMBED_FRAME_WIDTH, jpeg_q=EMBED_FRAME_JPEG_Q)


def _illustrate_note(markdown: str, frames_meta: dict | None) -> str:
    """Embed keyframes into the note.

    Two placement modes:
    1. Content-driven (vision path): the model emitted ``{frame:MM:SS}}``
       markers where a frame matches a section — they resolve to inline
       images; no mechanical cover/gallery rides on top.
    2. Mechanical (fallback, no markers): a cover image after the H1 and a
       关键帧图集 gallery at the end.
    Passes the markdown through untouched when no frame is usable.
    """
    markdown, embedded = _resolve_frame_markers(markdown, frames_meta)
    if embedded:
        return markdown
    frames = frames_meta.get("frames") if frames_meta else None
    if not isinstance(frames, list) or not frames:
        return markdown
    paths = [str(p) for p in frames if isinstance(p, str) and p]
    if not paths:
        return markdown

    entries: list[tuple[str, str]] = []
    for p in _select_embed_frames(paths):
        uri = _embed_frame_data_uri(p)
        if uri:
            entries.append((_frame_timestamp_label(p), uri))
    if not entries:
        logger.warning("illustrated note: no embeddable frames; keeping text-only")
        return markdown

    # Cover: the first embedded frame, right after the H1 title line.
    lines = markdown.split("\n")
    for i, line in enumerate(lines):
        if line.startswith("# "):
            lines.insert(i + 1, f"\n![封面]({entries[0][1]})")
            break
    markdown = "\n".join(lines)

    # Gallery at the end: timestamp caption + image per frame.
    gallery: list[str] = [_GALLERY_HEADING, ""]
    for label, uri in entries:
        if label:
            gallery += [f"**[{label}]**", ""]
        gallery += [f"![关键帧 {label}]({uri})", ""]
    return markdown.rstrip() + "\n\n" + "\n".join(gallery).rstrip() + "\n"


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


class _NoteGPT(GatewayChokePoint, UniversalGPT):
    """UniversalGPT specialised for the structured-note contract.

    The gateway-call plumbing (explicit max_tokens budget, null-content
    retry-once-with-larger-budget, usage accumulation) is the shared
    :class:`~engine.llm_base.GatewayChokePoint` mixin (WP-7 extraction);
    the slides facade uses the same mixin. Everything else stays vendored —
    chunking, merge loop, outline injection, transient retry/backoff and
    boundary cancellation:

    - ``create_messages`` / ``_build_merge_messages``: the site prompt pair.
    - ``_do_create`` / ``_chat_completion_create`` / ``_create_nonempty`` /
      ``_call_and_record``: inherited from the choke-point mixin — the single
      choke point for every LLM call (chunk AND merge).
    - checkpoint_dir is forced to None: ``gen/note.md`` is the resume marker.
    """

    def __init__(
        self,
        client,
        model: str,
        *,
        frame_block: str,
        frames: list[str] | None = None,
        vision: bool = False,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        retry_max_tokens: int = RETRY_MAX_TOKENS,
        **kwargs,
    ):
        kwargs.pop("checkpoint_dir", None)  # forced off by this facade
        super().__init__(client, model, checkpoint_dir=None, **kwargs)
        self._frame_block = frame_block
        self._frames = frames or []
        self._vision = vision
        # Embed cache: the vendored chunker calls create_messages repeatedly
        # (size estimation + the real call); without this, every estimation
        # pass re-runs ffmpeg per frame.
        self._image_cache: dict[str, str | None] = {}
        self._init_gateway(max_tokens=max_tokens, retry_max_tokens=retry_max_tokens)

    # Vision: frames attached per chunk, windowed to the chunk's time range.
    _CHUNK_FRAME_MARGIN_S = 60
    _CHUNK_FRAME_CAP = 12

    def _chunk_frame_images(self, segments) -> list[tuple[str, str]]:
        """(label, data_uri) pairs for the frames near this chunk's range.

        Best-effort: unreadable/undecodable frames are skipped; an empty
        result keeps the call text-only (and the marker block off too).
        """
        if not self._vision or not self._frames:
            return []
        paths = self._frames
        window = _segment_window(segments)
        if window is not None:
            t0, t1 = window
            lo = t0 - self._CHUNK_FRAME_MARGIN_S
            hi = t1 + self._CHUNK_FRAME_MARGIN_S
            windowed = []
            for p in paths:
                seconds = _filename_seconds(Path(p).name)
                if seconds is not None and lo <= seconds <= hi:
                    windowed.append(p)
            paths = windowed
        images: list[tuple[str, str]] = []
        for p in _select_embed_frames(paths, cap=self._CHUNK_FRAME_CAP):
            if p not in self._image_cache:
                self._image_cache[p] = _embed_frame_data_uri(p)
            uri = self._image_cache[p]
            if uri:
                label = f"关键帧 [{_frame_timestamp_label(p)}] {Path(p).name}"
                images.append((label, uri))
        return images

    def create_messages(self, segments, **kwargs):
        title = kwargs.get("title") or ""
        title_block = f"\n视频标题：\n{title}\n" if title else ""
        title_instruction = (
            "H1 一级标题使用给定的视频标题。"
            if title
            else "H1 一级标题：基于口播内容自拟一个准确概括视频的标题。"
        )
        content = _NOTE_PROMPT_TEMPLATE.format(
            title_block=title_block,
            title_instruction=title_instruction,
            frame_block=self._frame_block,
            segment_text=self._build_segment_text(segments),
        )
        images = self._chunk_frame_images(segments)
        if images:
            content += _VISION_MARKER_BLOCK
        outline = kwargs.get("outline")
        if outline:
            content += _OUTLINE_BLOCK.format(outline=outline)
        # Vision gateways receive list content (OpenAI image blocks); the
        # choke point degrades to text-only when a gateway rejects images.
        if images:
            return [multimodal_user_message(content, images)]
        return [{"role": "user", "content": content}]

    def _build_merge_messages(self, partials: list) -> list:
        merge_text = _MERGE_PROMPT + "\n\n" + "\n\n---\n\n".join(partials)
        return [{"role": "user", "content": merge_text}]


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
    frames_paths: list[str] | None = None
    if frames_meta and isinstance(frames_meta.get("frames"), list):
        frames_paths = [
            str(p) for p in frames_meta["frames"] if isinstance(p, str) and p
        ] or None
    frame_block = _build_frame_block(frames_meta, vision=cfg.llm.vision)

    provider = OpenAICompatibleProvider(
        api_key=cfg.llm.api_key,
        base_url=cfg.llm.base_url,
        proxy_url=cfg.proxy_url,
    )
    gpt = _NoteGPT(
        client=provider.get_client,
        model=cfg.llm.model,
        frame_block=frame_block,
        frames=frames_paths,
        vision=cfg.llm.vision,
        # 128k-aware chunking (2026-12-31): the transcript chunk budget is
        # derived from the gateway's context window (LLMConfig.max_context_tokens)
        # instead of the vendored 12k default — long videos stay in ONE call.
        max_tokens_per_chunk=chunk_budget(cfg.llm.max_context_tokens),
    )
    source = GPTSource(segment=segments, title=title, tags="")

    started = time.monotonic()
    markdown = gpt.summarize(source, cancel_event=cancel_event)
    wall_time_s = time.monotonic() - started

    markdown = _ensure_timeline_section(_strip_code_fence(markdown), frames_meta)
    markdown = _illustrate_note(markdown, frames_meta)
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
