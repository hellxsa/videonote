"""build_job_config tests (WP-3 base + WP-4 transcriber settings mapping).

No network: Settings is the test-process singleton, patched per test.
"""
from __future__ import annotations

from backend.app.config import settings
from backend.workers.config import build_job_config


def test_defaults_come_from_settings(data_dir):
    cfg = build_job_config(data_dir / "jobs" / "abc")
    assert cfg.job_dir == data_dir / "jobs" / "abc"
    assert cfg.model_dir == data_dir / "models"  # shared whisper cache (WP-3)
    assert cfg.transcriber == "faster-whisper"
    assert cfg.whisper_model == "small"
    assert cfg.whisper_device == "auto"
    assert cfg.groq is None  # no key configured -> no GroqConfig at all


def test_transcriber_settings_map_into_job_config(data_dir, monkeypatch):
    monkeypatch.setattr(settings, "transcriber", "groq")
    monkeypatch.setattr(settings, "whisper_model", "medium")
    monkeypatch.setattr(settings, "whisper_device", "cpu")
    monkeypatch.setattr(settings, "groq_api_key", "gk_test_key")

    cfg = build_job_config(data_dir / "jobs" / "abc")

    assert cfg.transcriber == "groq"
    assert cfg.whisper_model == "medium"
    assert cfg.whisper_device == "cpu"
    assert cfg.groq is not None
    assert cfg.groq.api_key == "gk_test_key"
    assert cfg.groq.base_url == "https://api.groq.com/openai/v1"  # engine default
    assert cfg.groq.model == "whisper-large-v3"  # engine default


def test_groq_key_absent_leaves_groq_none(data_dir, monkeypatch):
    monkeypatch.setattr(settings, "groq_api_key", "")
    cfg = build_job_config(data_dir / "jobs" / "abc")
    assert cfg.groq is None


def test_groq_key_never_appears_in_repr(data_dir, monkeypatch):
    # Contract: secrets live only in JobConfig (repr=False) and never reach
    # logs/reprs. Neither Settings nor the built JobConfig may render it.
    monkeypatch.setattr(settings, "groq_api_key", "gk_super_secret_sentinel")
    cfg = build_job_config(data_dir / "jobs" / "abc")
    assert "gk_super_secret_sentinel" not in repr(settings)
    assert "gk_super_secret_sentinel" not in repr(cfg)
    assert "gk_super_secret_sentinel" not in repr(cfg.groq)
