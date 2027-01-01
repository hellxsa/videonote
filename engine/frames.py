"""Frame extraction facade — interval sampling + cheap scene-change detection.

``extract(cfg, media_path, cancel_event=None)`` writes JPEG frames under
``gen/frames/`` with timestamp-carrying filenames ``frame_{mm}_{ss}.jpg``
(the vendored VideoReader convention, round-trippable through
``VideoReader.extract_time_from_filename``).

Sampling:
1. Interval sampling via the vendored VideoReader at cfg.frame_interval_s,
   capped at cfg.max_frames (adaptive interval widening for long videos is
   VideoReader's built-in behaviour).
2. Best-effort scene-change detection: one low-res (320p) ffmpeg decode pass
   with ``select='gt(scene,0.35)'`` + ``metadata=print``; each scene change
   adds one extra frame unless it lands within 1s of an existing frame. The
   pass is wrapped in try/except — a failure degrades to interval-only.

NO VLM ranking here (that is WP-5). Pure ffmpeg + vendored VideoReader.
"""
from __future__ import annotations

import base64
import logging
import os
import re
import subprocess
import tempfile
import threading
from pathlib import Path

from engine.config import JobConfig
from engine.vendor.downloaders.common import run_ffmpeg_cancellable
from engine.vendor.exceptions.task import TaskCancelledError, check_cancel
from engine.vendor.utils.video_reader import VideoReader

logger = logging.getLogger(__name__)

_SCENE_THRESHOLD = 0.35
_SCENE_TIMEOUT_S = 600
_SCENE_MAX_CANDIDATES = 200
_FRAME_NAME_RE = re.compile(r"frame_(\d+)_(\d{2})\.jpg")


def frame_filename(seconds: float) -> str:
    """Timestamp-carrying frame filename: frame_{mm}_{ss}.jpg."""
    mm = int(seconds // 60)
    ss = int(seconds % 60)
    return f"frame_{mm:02d}_{ss:02d}.jpg"


def _filename_seconds(name: str) -> float | None:
    match = _FRAME_NAME_RE.search(name)
    if not match:
        return None
    mm, ss = map(int, match.groups())
    return mm * 60 + ss


def embed_frame_data_uri(
    src: str, *, width: int = 640, jpeg_q: int = 5, timeout_s: int = 60
) -> str | None:
    """Downscale one frame to ``width`` px and return its JPEG base64 data URI.

    None on ANY failure (missing file, ffmpeg error, empty output): frames
    are best-effort context, callers skip the image and carry on. Shared by
    the note (embedding) and slides (vision prompt) stages so the downscale
    contract stays single-sourced.
    """
    fd, tmp = tempfile.mkstemp(prefix="vns-embed-", suffix=".jpg")
    os.close(fd)
    try:
        proc = subprocess.run(
            ["ffmpeg", "-y", "-i", src,
             "-vf", f"scale={width}:-2",
             "-q:v", str(jpeg_q), tmp],
            capture_output=True, timeout=timeout_s,
        )
        if proc.returncode != 0:
            return None
        data = Path(tmp).read_bytes()
        if not data:
            return None
        return "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _scene_timestamps(media_path: str, cancel_event: threading.Event | None) -> list[float]:
    """Cheap scene-change timestamps via one 320p decode pass. Never raises."""
    try:
        with tempfile.NamedTemporaryFile(
            "r", suffix=".txt", delete=False, encoding="utf-8"
        ) as tmp:
            meta_path = tmp.name
        cmd = [
            "ffmpeg", "-y", "-i", media_path,
            "-vf", f"scale=320:-2,select='gt(scene,{_SCENE_THRESHOLD})',"
                   f"metadata=print:file={meta_path}",
            "-an", "-f", "null", "-",
        ]
        check_cancel(cancel_event)
        run_ffmpeg_cancellable(
            cmd, cancel_event=cancel_event, timeout=_SCENE_TIMEOUT_S
        )
        text = Path(meta_path).read_text(encoding="utf-8", errors="replace")
    except TaskCancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — scene detection is best-effort
        logger.warning("场景检测失败（仅间隔抽帧）: %s", exc)
        return []
    finally:
        try:
            Path(meta_path).unlink(missing_ok=True)
        except OSError:
            pass

    timestamps: list[float] = []
    for line in text.splitlines():
        match = re.search(r"pts_time:([0-9]+\.?[0-9]*)", line)
        if match:
            try:
                timestamps.append(float(match.group(1)))
            except ValueError:
                continue
        if len(timestamps) >= _SCENE_MAX_CANDIDATES:
            break
    return timestamps


def _extract_frame_at(media_path: str, out_path: Path, ts: float,
                      cancel_event: threading.Event | None) -> bool:
    cmd = [
        "ffmpeg", "-ss", f"{ts:.3f}", "-i", media_path,
        "-frames:v", "1", "-q:v", "2", "-y", str(out_path),
        "-hide_banner", "-loglevel", "error",
    ]
    try:
        run_ffmpeg_cancellable(cmd, cancel_event=cancel_event, timeout=120)
        return out_path.exists() and out_path.stat().st_size > 0
    except TaskCancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — single-frame failure is skipped
        logger.debug("场景帧提取失败 t=%.2fs: %s", ts, exc)
        return False


def extract(
    cfg: JobConfig,
    media_path: str | Path,
    cancel_event: threading.Event | None = None,
) -> list[Path]:
    """Extract frames for one job; returns the frame paths in time order."""
    check_cancel(cancel_event)
    media_path = str(media_path)
    frames_dir = cfg.gen_dir / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)

    reader = VideoReader(
        media_path,
        frame_interval=cfg.frame_interval_s,
        frame_dir=str(frames_dir),
        dedupe_enabled=True,
        cancel_event=cancel_event,
    )
    interval_frames = [Path(p) for p in reader.extract_frames(
        max_frames=cfg.max_frames, cancel_event=cancel_event
    )]

    existing_seconds = {
        s for s in (_filename_seconds(p.name) for p in interval_frames) if s is not None
    }

    scene_frames: list[Path] = []
    for ts in _scene_timestamps(media_path, cancel_event):
        check_cancel(cancel_event)
        if any(abs(ts - s) < 1.0 for s in existing_seconds):
            continue
        if len(scene_frames) >= cfg.max_frames:
            break
        out_path = frames_dir / frame_filename(ts)
        if out_path.exists():
            continue
        if _extract_frame_at(media_path, out_path, ts, cancel_event):
            scene_frames.append(out_path)
            existing_seconds.add(ts)

    frames = sorted(interval_frames + scene_frames, key=lambda p: p.name)
    if not frames:
        logger.warning("未提取到任何帧（媒体可能无视频流）: %s", media_path)
    return frames
