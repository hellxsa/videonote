"""Transcribe facade — subtitle-first, ASR fallback, deterministic artifacts.

``transcribe(cfg, source, cancel_event=None)`` turns one downloaded source
into a TranscriptResult and writes the canonical artifacts:

    gen/transcript.json  {language, full_text, segments:[{start,end,text}]}
    gen/transcript.srt   SubRip
    gen/transcript.vtt   WebVTT

``source`` is a :class:`engine.download.DownloadResult` (uses its
``subtitles_path`` sidecar when present → subtitle-first) or a plain media
path (``str`` / ``Path`` → ASR directly).

Engine choice (``cfg.transcriber``):
- ``"faster-whisper"``: local WhisperTranscriber on cfg.whisper_model /
  cfg.whisper_device, model cache under cfg.whisper_model_dir.
- ``"groq"``: GroqTranscriber with cfg.groq credentials (raises
  EngineConfigError when cfg.groq is None).

Contract: explicit args, no os.environ, no DB, cooperative cancel_event.
"""
from __future__ import annotations

import json
import logging
import subprocess
import threading
from pathlib import Path

from engine.config import JobConfig
from engine.download import DownloadResult
from engine.errors import EngineConfigError, NoAudioStreamError
from engine.export.json import to_json
from engine.export.srt import to_srt
from engine.export.vtt import to_vtt
from engine.vendor.exceptions.task import check_cancel
from engine.vendor.models.transcriber_model import TranscriptResult, TranscriptSegment
from engine.vendor.utils.json_store import write_text_atomic

logger = logging.getLogger(__name__)

SourceArg = DownloadResult | str | Path


def _parse_subtitle_sidecar(path: str) -> TranscriptResult | None:
    """Rebuild a TranscriptResult from a platform subtitle sidecar JSON.

    Returns None when the file is missing/corrupt/empty so the caller falls
    back to ASR instead of failing the job.
    """
    p = Path(path)
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("字幕 sidecar 解析失败（降级 ASR）: %s", exc)
        return None
    segments_raw = data.get("segments") or []
    if not isinstance(segments_raw, list) or not segments_raw:
        return None
    segments = []
    for seg in segments_raw:
        if not isinstance(seg, dict):
            return None
        try:
            segments.append(
                TranscriptSegment(
                    start=float(seg.get("start", 0)),
                    end=float(seg.get("end", 0)),
                    text=str(seg.get("text", "")),
                    speaker=seg.get("speaker"),
                )
            )
        except (TypeError, ValueError):
            return None
    full_text = data.get("full_text") or " ".join(s.text for s in segments)
    return TranscriptResult(
        language=data.get("language"),
        full_text=full_text,
        segments=segments,
        raw={"source": "platform_subtitles", "path": str(p)},
    )


def _resolve_source(source) -> tuple[str, str | None]:
    """Return (media_path, subtitles_path_or_None) from a facade source arg."""
    if isinstance(source, (str, Path)):
        return str(source), None
    if isinstance(source, DownloadResult):
        return source.file_path, source.subtitles_path
    raise ValueError(
        "transcribe source 必须是 DownloadResult 或媒体文件路径（str/Path）"
    )


def _build_whisper(cfg: JobConfig):
    from engine.vendor.transcriber.whisper import WhisperTranscriber

    device = cfg.whisper_device
    if device == "mps":
        # ctranslate2 (faster-whisper) has no MPS backend; degrade loudly.
        logger.warning("whisper_device='mps' 不受 faster-whisper 支持，回退 CPU")
        device = "cpu"
    elif device == "auto":
        # Upstream semantics: non-cpu values probe CUDA and fall back to CPU.
        device = "cuda"
    return WhisperTranscriber(
        model_size=cfg.whisper_model,
        device=device,
        model_dir=str(cfg.whisper_model_dir),
    )


def _build_groq(cfg: JobConfig):
    from engine.vendor.transcriber.groq import GroqTranscriber

    if cfg.groq is None or not cfg.groq.api_key:
        raise EngineConfigError(
            "cfg.transcriber='groq' 需要 cfg.groq（api_key/base_url/model）"
        )
    return GroqTranscriber(
        api_key=cfg.groq.api_key,
        base_url=cfg.groq.base_url,
        model=cfg.groq.model,
        proxy_url=cfg.proxy_url,
    )


def _has_audio_stream(media_path: str) -> bool:
    """ffprobe: 文件是否含至少一条音频流。

    SITE 修复（2026-12-31）：无声/仅视频源的媒体在旧路径下直到 ffmpeg 转换
    才失败，且只留裸退出码。ASR 前显式探测，给出稳定错误码 no_audio_stream
    与人类可读信息。探测本身失败不拒转写——让下游 ffmpeg 暴露真实错误。
    """
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=codec_type", "-of", "csv=p=0", media_path],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return True
    if proc.returncode != 0:
        # ffprobe 无法解析（文件不存在/损坏/非媒体）——不据此判定无音轨，
        # 让下游 ffmpeg/转写器暴露真实错误（契约测试用假路径即此情形）。
        return True
    return bool(proc.stdout.strip())


def transcribe(
    cfg: JobConfig,
    source,
    cancel_event: threading.Event | None = None,
) -> TranscriptResult:
    """Produce + persist the transcript artifacts for one job."""
    check_cancel(cancel_event)
    media_path, subtitles_path = _resolve_source(source)

    result: TranscriptResult | None = None
    if subtitles_path:
        result = _parse_subtitle_sidecar(subtitles_path)
        if result is None:
            logger.info("字幕 sidecar 不可用，走 ASR: %s", subtitles_path)

    if result is None:
        if not _has_audio_stream(media_path):
            logger.warning("媒体无音频流，无法 ASR: %s", media_path)
            raise NoAudioStreamError(
                "该媒体没有音轨（视频可能本身无声，或下载不完整），无法转写。"
            )
        if cfg.transcriber == "groq":
            transcriber = _build_groq(cfg)
            try:
                result = transcriber.transcript(
                    media_path, cancel_event=cancel_event, language=cfg.language
                )
            finally:
                transcriber.close()
        elif cfg.transcriber == "faster-whisper":
            transcriber = _build_whisper(cfg)
            result = transcriber.transcript(
                media_path, cancel_event=cancel_event, language=cfg.language
            )
        else:
            raise EngineConfigError(
                f"未知转写引擎 {cfg.transcriber!r}（支持 faster-whisper / groq）"
            )

    # An empty segment list is a legitimate ASR outcome (music-only / silent
    # sources); the engine stays mechanical and persists what it got — the
    # worker decides whether an empty transcript fails the job.
    cfg.gen_dir.mkdir(parents=True, exist_ok=True)
    write_text_atomic(cfg.gen_dir / "transcript.json", to_json(result))
    write_text_atomic(cfg.gen_dir / "transcript.srt", to_srt(result.segments))
    write_text_atomic(cfg.gen_dir / "transcript.vtt", to_vtt(result.segments))
    logger.info(
        "转写完成: %d 段, language=%s, 产物落盘 %s",
        len(result.segments), result.language, cfg.gen_dir,
    )
    return result
