"""Download facade — the only download API the backend calls.

``fetch_url(url, cfg, cancel_event=None)`` resolves the platform with the
vendored ``media_source.detect_platform`` logic, downloads the source media
into ``cfg.raw_dir`` with the vendored downloaders, and best-effort fetches
platform subtitles (YouTube InnerTube / Bilibili player API) into a JSON
sidecar under ``cfg.raw_dir``.

Contract (docs/CONTRACTS.md):
- explicit args in, dataclass out; never reads os.environ, never touches a DB;
- cancel_event is honored cooperatively (vendored downloaders raise
  TaskCancelledError when it is set);
- unsupported platforms raise PlatformUnsupportedError with the stable code
  ``platform_unsupported``.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from pathlib import Path

from engine.config import JobConfig
from engine.errors import PlatformUnsupportedError
from engine.export.json import to_json
from engine.vendor.downloaders.bilibili_downloader import BilibiliDownloader
from engine.vendor.downloaders.generic_downloader import GenericDownloader
from engine.vendor.downloaders.local_downloader import LocalDownloader
from engine.vendor.downloaders.youtube_downloader import YoutubeDownloader
from engine.vendor.exceptions.task import TaskCancelledError, check_cancel
from engine.vendor.models.audio_model import AudioDownloadResult
from engine.vendor.utils.json_store import write_text_atomic
from engine.vendor.utils.media_source import detect_platform

logger = logging.getLogger(__name__)

# MVP scope (videonote-website-plan.md §2): YouTube / Bilibili public videos,
# local files, and the yt-dlp generic fallback. Login-gated platforms
# (douyin/xiaohongshu/kuaishou/xiaoyuzhou) and tiktok are out of scope.
SUPPORTED_PLATFORMS = frozenset({"youtube", "bilibili", "local", "generic"})


@dataclass(frozen=True)
class DownloadResult:
    """What fetch_url produced for one job.

    file_path is the raw media under cfg.raw_dir: for platform sources the
    merged video (mp4) when the source provides one — frame extraction
    (WP-5) needs video — falling back to audio-only for audio-only sources
    or video-download failures; for local sources the converted mp3.
    subtitles_path is the platform subtitle sidecar JSON under cfg.raw_dir,
    or None when the platform has no usable subtitles (transcribe then falls
    back to ASR).
    """

    file_path: str
    platform: str
    title: str
    duration_s: float | None
    subtitles_path: str | None = None


def resolve_platform(url: str) -> str:
    """Map a URL/local path to an engine-supported platform name.

    Raises PlatformUnsupportedError (code ``platform_unsupported``) for
    login-gated or out-of-scope platforms. No network access here.
    """
    platform = detect_platform(url)
    if platform not in SUPPORTED_PLATFORMS:
        raise PlatformUnsupportedError(
            f"平台 {platform!r} 不在站点 MVP 支持范围（youtube / bilibili / "
            "local / generic）；登录受限平台不提供服务"
        )
    return platform


def _write_subtitle_sidecar(cfg: JobConfig, video_id: str, result) -> str | None:
    """Persist a platform TranscriptResult as a JSON sidecar under raw_dir.

    Deterministic {language, full_text, segments} shape (engine.export.json),
    re-parseable by engine.transcribe for subtitle-first transcription.
    Returns the sidecar path, or None when there are no segments.
    """
    if result is None or not result.segments:
        return None
    path = Path(cfg.raw_dir) / f"{video_id}.subtitles.json"
    write_text_atomic(path, to_json(result))
    return str(path)


def _fetch_platform_media(
    url: str,
    cfg: JobConfig,
    downloader,
    cancel_event: threading.Event | None,
) -> tuple[AudioDownloadResult, str | None]:
    """Metadata pass + video download (+ audio fallback) for one platform.

    Returns (metadata, video_path_or_None). The metadata pass uses
    skip_download=True (no media bytes); the video is then fetched via
    download_video when the source provides one. Audio-only sources (or
    video failures) fall back to the vendored audio download so
    transcription still has material.
    """
    meta = downloader.download(
        url, output_dir=str(cfg.raw_dir), skip_download=True, cancel_event=cancel_event
    )
    video_path: str | None = None
    try:
        check_cancel(cancel_event)
        video_path = downloader.download_video(
            url, output_dir=str(cfg.raw_dir), cancel_event=cancel_event
        )
    except TaskCancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — audio-only sites / video failure
        logger.warning("视频下载失败（回退音频）: %s", exc)
        video_path = None
    if video_path and Path(video_path).exists() and Path(video_path).stat().st_size > 0:
        return meta, video_path
    # audio fallback: a real download this time (the metadata pass wrote nothing)
    audio_meta = downloader.download(
        url, output_dir=str(cfg.raw_dir), cancel_event=cancel_event
    )
    if audio_meta.file_path and Path(audio_meta.file_path).exists():
        return audio_meta, None
    return meta, None


def fetch_url(
    url: str,
    cfg: JobConfig,
    cancel_event: threading.Event | None = None,
) -> DownloadResult:
    """Download source media (+ best-effort platform subtitles) for one job."""
    check_cancel(cancel_event)
    platform = resolve_platform(url)
    cfg.raw_dir.mkdir(parents=True, exist_ok=True)

    if platform == "local":
        downloader: object = LocalDownloader()
        meta: AudioDownloadResult = downloader.download(  # type: ignore[attr-defined]
            url, output_dir=str(cfg.raw_dir), cancel_event=cancel_event
        )
        return DownloadResult(
            file_path=meta.file_path or url,
            platform="local",
            title=meta.title,
            duration_s=meta.duration or None,
            subtitles_path=None,
        )

    if platform == "youtube":
        downloader = YoutubeDownloader(proxy=cfg.proxy_url)  # type: ignore[assignment]
    elif platform == "bilibili":
        downloader = BilibiliDownloader()  # type: ignore[assignment]
    else:
        downloader = GenericDownloader(proxy=cfg.proxy_url)  # type: ignore[assignment]

    meta, video_path = _fetch_platform_media(url, cfg, downloader, cancel_event)

    # Best-effort platform subtitles: never fail the download over them.
    subtitles_path: str | None = None
    try:
        check_cancel(cancel_event)
        sub_result = downloader.download_subtitles(  # type: ignore[attr-defined]
            url, cancel_event=cancel_event
        )
        subtitles_path = _write_subtitle_sidecar(cfg, meta.video_id, sub_result)
    except TaskCancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — subtitle fetch is optional
        logger.warning("平台字幕获取失败（降级 ASR）: %s", exc)

    return DownloadResult(
        file_path=video_path or meta.file_path,
        platform=platform,
        title=meta.title or "",
        duration_s=meta.duration or None,
        subtitles_path=subtitles_path,
    )
