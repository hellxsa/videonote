"""Engine contract tests — stubs only: no network, no model downloads.

Covers the facades' observable contracts:
- platform detection table (youtube/bilibili hosts, local paths, generic
  fallback, unsupported platforms → typed error with stable code);
- transcript JSON/SRT/VTT rendering against fixture segments (golden strings);
- frame filename/timestamp convention (round-trip through VideoReader);
- subtitle-first transcription and ASR fallback with a stubbed transcriber;
- groq engine without credentials → EngineConfigError;
- cooperative cancellation before any side effect.
"""
from __future__ import annotations

import json
import threading

import pytest

from engine.config import GroqConfig, JobConfig
from engine.download import DownloadResult, fetch_url, resolve_platform
from engine.errors import EngineConfigError, PlatformUnsupportedError
from engine.export.json import to_json
from engine.export.srt import to_srt
from engine.export.vtt import to_vtt
from engine.frames import frame_filename
from engine.transcribe import transcribe
from engine.vendor.exceptions.task import TaskCancelledError
from engine.vendor.models.transcriber_model import TranscriptResult, TranscriptSegment
from engine.vendor.utils.video_reader import VideoReader

# ---------------------------------------------------------------- platform

@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "youtube"),
        ("https://youtu.be/dQw4w9WgXcQ", "youtube"),
        ("https://www.youtube.com/shorts/dQw4w9WgXcQ", "youtube"),
        ("https://m.youtube.com/watch?v=dQw4w9WgXcQ", "youtube"),
        ("https://www.bilibili.com/video/BV1xx411c7mu", "bilibili"),
        ("https://b23.tv/abc123", "bilibili"),
        ("https://www.bilibili.com/bangumi/play/ep123", "bilibili"),
        ("https://example.com/some/video/page", "generic"),
        ("https://vimeo.com/123456", "generic"),
    ],
)
def test_detect_supported_platforms(url, expected):
    assert resolve_platform(url) == expected


def test_detect_local_paths(tmp_path):
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"x")
    assert resolve_platform(str(media)) == "local"
    assert resolve_platform("/definitely/missing/file.mp4") == "local"


@pytest.mark.parametrize(
    "url",
    [
        "https://www.douyin.com/video/7000000000000000000",
        "https://v.douyin.com/abc/",
        "https://www.xiaohongshu.com/explore/64f00000000000001234abcd",
        "https://xhslink.com/abc",
        "https://www.kuaishou.com/short-video/abc",
        "https://www.xiaoyuzhoufm.com/episode/64f00000000000001234abcd",
        "https://www.tiktok.com/@user/video/123",
    ],
)
def test_unsupported_platforms_raise_typed_error(url):
    with pytest.raises(PlatformUnsupportedError) as exc_info:
        resolve_platform(url)
    assert exc_info.value.code == "platform_unsupported"


def test_fetch_url_unsupported_platform_raises_before_network(tmp_path):
    cfg = JobConfig(job_dir=tmp_path)
    with pytest.raises(PlatformUnsupportedError) as exc_info:
        fetch_url("https://www.douyin.com/video/7000000000000000000", cfg)
    assert exc_info.value.code == "platform_unsupported"
    # no side effects: nothing written, no dirs created
    assert not (tmp_path / "raw").exists()


def test_detect_empty_url_raises():
    with pytest.raises(ValueError):
        resolve_platform("")


# ------------------------------------------------------------- rendering

FIXTURE_SEGMENTS = [
    TranscriptSegment(start=0.0, end=3.5, text="你好，世界"),
    TranscriptSegment(start=3.5, end=7.0, text="second line --> not an arrow"),
]


def test_srt_rendering_golden():
    expected = (
        "1\n"
        "00:00:00,000 --> 00:00:03,500\n"
        "你好，世界\n"
        "\n"
        "2\n"
        "00:00:03,500 --> 00:00:07,000\n"
        "second line → not an arrow\n"
    )
    assert to_srt(FIXTURE_SEGMENTS) == expected


def test_vtt_rendering_golden():
    expected = (
        "WEBVTT\n"
        "\n"
        "00:00:00.000 --> 00:00:03.500\n"
        "你好，世界\n"
        "\n"
        "00:00:03.500 --> 00:00:07.000\n"
        "second line → not an arrow\n"
    )
    assert to_vtt(FIXTURE_SEGMENTS) == expected


def test_json_rendering_structure():
    result = TranscriptResult(
        language="zh",
        full_text="你好，世界 second line --> not an arrow",
        segments=FIXTURE_SEGMENTS,
    )
    data = json.loads(to_json(result))
    assert data["language"] == "zh"
    assert data["segments"] == [
        {"start": 0.0, "end": 3.5, "text": "你好，世界"},
        {"start": 3.5, "end": 7.0, "text": "second line --> not an arrow"},
    ]
    # dict input renders identically to the dataclass input
    assert to_json(data) == to_json(result)


def test_speaker_preserved_in_json():
    segs = [TranscriptSegment(start=0.0, end=1.0, text="hi", speaker="SPEAKER_00")]
    data = json.loads(to_json(TranscriptResult(language="en", full_text="hi", segments=segs)))
    assert data["segments"][0]["speaker"] == "SPEAKER_00"


# ---------------------------------------------------------------- frames

def test_frame_filename_convention():
    assert frame_filename(0) == "frame_00_00.jpg"
    assert frame_filename(65) == "frame_01_05.jpg"
    assert frame_filename(3725) == "frame_62_05.jpg"


def test_frame_filename_roundtrips_through_video_reader():
    reader = VideoReader.__new__(VideoReader)  # no ffmpeg needed for name parsing
    for seconds in (0, 5, 65, 599, 3725):
        name = frame_filename(seconds)
        assert reader.extract_time_from_filename(name) == float(seconds)


# ------------------------------------------------------------- transcribe

def _sidecar(tmp_path, **overrides):
    payload = {
        "language": "zh",
        "full_text": "第一句 第二句",
        "segments": [
            {"start": 0.0, "end": 2.5, "text": "第一句"},
            {"start": 2.5, "end": 5.0, "text": "第二句"},
        ],
    }
    payload.update(overrides)
    path = tmp_path / "subs.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return str(path)


def test_transcribe_subtitle_first_no_asr(tmp_path):
    """Sidecar present → transcript rendered from it; the (nonexistent) media
    file proves ASR was never touched."""
    cfg = JobConfig(job_dir=tmp_path)
    sidecar = _sidecar(tmp_path)
    source = DownloadResult(
        file_path=str(tmp_path / "missing.mp3"),
        platform="youtube",
        title="t",
        duration_s=5.0,
        subtitles_path=sidecar,
    )
    result = transcribe(cfg, source)
    assert len(result.segments) == 2
    assert result.language == "zh"
    assert result.segments[0].text == "第一句"
    for name in ("transcript.json", "transcript.srt", "transcript.vtt"):
        assert (cfg.gen_dir / name).exists(), name
    data = json.loads((cfg.gen_dir / "transcript.json").read_text(encoding="utf-8"))
    assert [s["text"] for s in data["segments"]] == ["第一句", "第二句"]
    assert "第一句" in (cfg.gen_dir / "transcript.srt").read_text(encoding="utf-8")
    assert (cfg.gen_dir / "transcript.vtt").read_text(encoding="utf-8").startswith("WEBVTT")


def test_transcribe_falls_back_to_asr_when_sidecar_missing(tmp_path, monkeypatch):
    cfg = JobConfig(job_dir=tmp_path)
    source = DownloadResult(
        file_path=str(tmp_path / "audio.mp3"),
        platform="bilibili",
        title="t",
        duration_s=5.0,
        subtitles_path=str(tmp_path / "gone.json"),
    )

    class FakeWhisper:
        def __init__(self):
            self.calls = []

        def transcript(self, file_path, cancel_event=None, language=None):
            self.calls.append(file_path)
            return TranscriptResult(
                language="en",
                full_text="hello",
                segments=[TranscriptSegment(start=0.0, end=1.0, text="hello")],
            )

    fake = FakeWhisper()
    monkeypatch.setattr("engine.transcribe._build_whisper", lambda cfg_: fake)
    result = transcribe(cfg, source)
    assert fake.calls == [str(tmp_path / "audio.mp3")]
    assert result.full_text == "hello"
    assert (cfg.gen_dir / "transcript.json").exists()


def test_transcribe_plain_media_path_goes_to_asr(tmp_path, monkeypatch):
    cfg = JobConfig(job_dir=tmp_path, whisper_model="tiny", whisper_device="cpu")
    monkeypatch.setattr(
        "engine.transcribe._build_whisper",
        lambda cfg_: type(
            "Fake",
            (),
            {"transcript": lambda self, p, cancel_event=None, language=None: TranscriptResult(
                language=None, full_text="", segments=[]
            )},
        )(),
    )
    result = transcribe(cfg, str(tmp_path / "audio.mp3"))
    # empty segments are a legitimate outcome and still produce artifacts
    assert result.segments == []
    assert (cfg.gen_dir / "transcript.srt").exists()


def test_transcribe_groq_without_credentials_raises(tmp_path):
    cfg = JobConfig(job_dir=tmp_path, transcriber="groq", groq=None)
    with pytest.raises(EngineConfigError) as exc_info:
        transcribe(cfg, str(tmp_path / "audio.mp3"))
    assert exc_info.value.code == "engine_config"


def test_transcribe_unknown_engine_raises(tmp_path):
    cfg = JobConfig(job_dir=tmp_path)
    object.__setattr__(cfg, "transcriber", "funasr")  # frozen dataclass escape hatch
    with pytest.raises(EngineConfigError):
        transcribe(cfg, str(tmp_path / "audio.mp3"))


def test_transcribe_accepts_groq_config_construction(tmp_path, monkeypatch):
    """cfg.groq present → GroqTranscriber built with explicit credentials."""
    cfg = JobConfig(
        job_dir=tmp_path,
        transcriber="groq",
        groq=GroqConfig(api_key="gsk-test", model="whisper-large-v3"),
    )
    captured = {}

    class FakeGroq:
        def transcript(self, file_path, cancel_event=None, language=None):
            return TranscriptResult(language="en", full_text="ok", segments=[])

        def close(self):
            captured["closed"] = True

    monkeypatch.setattr("engine.transcribe._build_groq", lambda cfg_: FakeGroq())
    result = transcribe(cfg, str(tmp_path / "audio.mp3"))
    assert result.full_text == "ok"
    assert captured.get("closed") is True


# ----------------------------------------------------------------- cancel

def test_transcribe_cancelled_before_work(tmp_path):
    event = threading.Event()
    event.set()
    cfg = JobConfig(job_dir=tmp_path)
    with pytest.raises(TaskCancelledError):
        transcribe(cfg, str(tmp_path / "audio.mp3"), cancel_event=event)
    assert not cfg.gen_dir.exists()


def test_fetch_url_cancelled_before_work(tmp_path):
    event = threading.Event()
    event.set()
    cfg = JobConfig(job_dir=tmp_path)
    with pytest.raises(TaskCancelledError):
        fetch_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ", cfg, cancel_event=event)
    assert not (tmp_path / "raw").exists()


def test_frames_cancelled_before_work(tmp_path):
    from engine.frames import extract

    event = threading.Event()
    event.set()
    cfg = JobConfig(job_dir=tmp_path)
    with pytest.raises(TaskCancelledError):
        extract(cfg, str(tmp_path / "video.mp4"), cancel_event=event)
