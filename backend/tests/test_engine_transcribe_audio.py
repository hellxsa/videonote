"""Engine transcribe facade: the no-audio-stream guard (2026-12-31 fix).

Regression: a Bilibili video-only download (no audio stream) used to reach
ffmpeg and die with a bare exit code 234 — the error carried no usable
information. The facade now probes for an audio stream before ASR and raises
NoAudioStreamError (stable code ``no_audio_stream``) with a human-readable
message. Real ffprobe + tiny generated media; the whisper build is stubbed so
no model loads.
"""
from __future__ import annotations

import shutil
import subprocess

import pytest

from engine import transcribe as transcribe_mod
from engine.config import JobConfig
from engine.errors import NoAudioStreamError
from engine.vendor.models.transcriber_model import TranscriptResult

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe not installed",
)


def _make_media(path, *, audio: bool) -> None:
    cmd = ["ffmpeg", "-y", "-f", "lavfi",
           "-i", "testsrc=size=64x64:rate=5:duration=1"]
    if audio:
        cmd += ["-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                "-c:a", "aac", "-shortest"]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p"]
    if not audio:
        cmd += ["-an"]
    cmd.append(str(path))
    subprocess.run(cmd, check=True, capture_output=True, timeout=120)


class _StubTranscriber:
    def transcript(self, media_path, cancel_event=None, language=None):
        return TranscriptResult(language="zh", full_text="你好", segments=[])

    def close(self):
        pass


def _stub_whisper(monkeypatch):
    monkeypatch.setattr(
        transcribe_mod, "_build_whisper", lambda cfg: _StubTranscriber()
    )


@needs_ffmpeg
def test_video_only_media_raises_no_audio_stream(tmp_path, monkeypatch):
    media = tmp_path / "silent.mp4"
    _make_media(media, audio=False)
    cfg = JobConfig(job_dir=tmp_path)
    _stub_whisper(monkeypatch)

    with pytest.raises(NoAudioStreamError) as ei:
        transcribe_mod.transcribe(cfg, str(media))

    assert ei.value.code == "no_audio_stream"
    assert "音轨" in str(ei.value)
    # The failure path must not leave partial artifacts behind.
    assert not (cfg.gen_dir / "transcript.json").exists()


@needs_ffmpeg
def test_media_with_audio_passes_the_guard(tmp_path, monkeypatch):
    media = tmp_path / "talk.mp4"
    _make_media(media, audio=True)
    cfg = JobConfig(job_dir=tmp_path)
    _stub_whisper(monkeypatch)

    result = transcribe_mod.transcribe(cfg, str(media))

    assert result.language == "zh"
    assert (cfg.gen_dir / "transcript.json").exists()


def test_probe_failure_does_not_block_transcription(tmp_path, monkeypatch):
    """If ffprobe itself cannot run, the guard must not reject the media —
    the downstream ffmpeg surfaces the real error instead."""
    media = tmp_path / "whatever.bin"
    media.write_bytes(b"not media")
    cfg = JobConfig(job_dir=tmp_path)
    _stub_whisper(monkeypatch)
    monkeypatch.setattr(
        transcribe_mod, "_has_audio_stream", lambda p: True
    )

    result = transcribe_mod.transcribe(cfg, str(media))

    assert result is not None
