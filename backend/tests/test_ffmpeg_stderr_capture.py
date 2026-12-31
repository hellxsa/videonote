"""run_ffmpeg_cancellable: stderr capture into failure messages (2026-12-31).

Regression: the wrapper sent ffmpeg's stderr to DEVNULL, so a failing
conversion surfaced only as a bare exit code (a Bilibili video-only download
died as "退出码 234" with zero diagnostic). stderr is now captured to a temp
file and its tail rides along in the failure/timeout message.
"""
from __future__ import annotations

import shutil
import subprocess

import pytest

from engine.vendor.downloaders.common import run_ffmpeg_cancellable

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg not installed"
)


@needs_ffmpeg
def test_failure_message_carries_ffmpeg_stderr(tmp_path):
    out = tmp_path / "out.f32"
    with pytest.raises(RuntimeError) as ei:
        run_ffmpeg_cancellable(
            ["ffmpeg", "-y", "-i", str(tmp_path / "nonexistent.mp4"),
             "-f", "f32le", "-acodec", "pcm_f32le", "-ac", "1", "-ar", "16000",
             str(out)],
            timeout=30,
            output_path=str(out),
            require_nonzero=True,
        )
    msg = str(ei.value)
    assert "ffmpeg 转换失败" in msg
    # ffmpeg's own words must be in there, not just the exit code.
    assert "nonexistent.mp4" in msg


@needs_ffmpeg
def test_success_writes_output_and_no_error(tmp_path):
    src = tmp_path / "tone.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i",
         "sine=frequency=440:duration=1", "-ar", "44100", str(src)],
        check=True, capture_output=True, timeout=60,
    )
    out = tmp_path / "out.f32"
    run_ffmpeg_cancellable(
        ["ffmpeg", "-y", "-i", str(src),
         "-f", "f32le", "-acodec", "pcm_f32le", "-ac", "1", "-ar", "16000",
         str(out)],
        timeout=30,
        output_path=str(out),
        require_nonzero=True,
    )
    assert out.exists() and out.stat().st_size > 0
    # 16kHz mono float32 for 1s ≈ 64000 bytes.
    assert out.stat().st_size > 16000


@needs_ffmpeg
def test_explicit_stderr_passthrough_still_works(tmp_path):
    """Callers that pass an explicit stderr target are untouched by capture."""
    src = tmp_path / "tone.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i",
         "sine=frequency=440:duration=1", "-ar", "44100", str(src)],
        check=True, capture_output=True, timeout=60,
    )
    out = tmp_path / "out.f32"
    with open(tmp_path / "ffmpeg.log", "wb") as log:
        run_ffmpeg_cancellable(
            ["ffmpeg", "-y", "-i", str(src),
             "-f", "f32le", "-acodec", "pcm_f32le", "-ac", "1", "-ar", "16000",
             str(out)],
            timeout=30,
            stderr=log,
            output_path=str(out),
            require_nonzero=True,
        )
    assert out.exists()
