"""Integration test: one real faster-whisper (tiny, CPU) transcription.

Skipped unless VNS_RUN_INTEGRATION=1. Generates a short spoken WAV with the
macOS ``say`` command + ffmpeg (falls back to a 3s sine tone where ``say`` is
unavailable), runs it through engine.transcribe and asserts STRUCTURE only —
segments list exists, transcript.json/srt/vtt written, JSON parses. Text
quality is not asserted (a 3s tone/sentence says nothing about ASR quality).

The tiny model is ~75MB; nothing larger is ever downloaded here.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from engine.config import JobConfig
from engine.transcribe import transcribe

pytestmark = pytest.mark.integration


@pytest.fixture
def integration_gate():
    if os.environ.get("VNS_RUN_INTEGRATION") != "1":
        pytest.skip("integration test: set VNS_RUN_INTEGRATION=1 to run")
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        pytest.skip("integration test: ffmpeg/ffprobe not available")


def _make_speech_wav(out_path: Path) -> str:
    """Return the generation method used: 'say' or 'sine'."""
    if shutil.which("say"):
        aiff = out_path.with_suffix(".aiff")
        sentence = "Hello world. This is a speech recognition test."
        for voice_args in (["-v", "Samantha", "-r", "150"], []):
            try:
                subprocess.run(
                    ["say", *voice_args, "-o", str(aiff), sentence],
                    check=True, capture_output=True, timeout=60,
                )
                break
            except subprocess.CalledProcessError:
                continue
        else:
            raise RuntimeError("say failed to synthesize speech")
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(aiff), "-ar", "16000", "-ac", "1", str(out_path)],
            check=True, capture_output=True, timeout=60,
        )
        aiff.unlink(missing_ok=True)
        return "say"
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
         "-ar", "16000", "-ac", "1", str(out_path)],
        check=True, capture_output=True, timeout=60,
    )
    return "sine"


def test_transcribe_tiny_cpu_structure(tmp_path, integration_gate, capsys):
    wav = tmp_path / "sample.wav"
    method = _make_speech_wav(wav)
    assert wav.exists() and wav.stat().st_size > 0

    cfg = JobConfig(
        job_dir=tmp_path / "job",
        transcriber="faster-whisper",
        whisper_model="tiny",
        whisper_device="cpu",
        # stable temp cache so repeated integration runs don't re-download
        # the ~75MB tiny model (still tiny-only, nothing larger)
        model_dir=Path(tempfile.gettempdir()) / "videonote-integration-models",
    )
    start = time.perf_counter()
    result = transcribe(cfg, str(wav))
    elapsed = time.perf_counter() - start

    # structure only
    assert isinstance(result.segments, list)
    for name in ("transcript.json", "transcript.srt", "transcript.vtt"):
        assert (cfg.gen_dir / name).exists(), f"missing {name}"
    data = json.loads((cfg.gen_dir / "transcript.json").read_text(encoding="utf-8"))
    assert set(data) >= {"language", "full_text", "segments"}
    assert isinstance(data["segments"], list)
    for seg in data["segments"]:
        assert set(seg) >= {"start", "end", "text"}

    with capsys.disabled():
        print(
            f"\nPERF: faster-whisper tiny on CPU, {method}-generated short wav, "
            f"transcribe wall time = {elapsed:.2f}s, segments = {len(result.segments)}"
        )
