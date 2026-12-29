"""WP-0 gate: importing engine must not mutate global state.

WP-1 deepens this file with facade behavior tests over the vendored pipeline.
"""
from __future__ import annotations

import os
from dataclasses import FrozenInstanceError

import pytest


def test_import_engine_does_not_mutate_env():
    before = dict(os.environ)
    import engine  # noqa: F401
    import engine.config  # noqa: F401
    assert dict(os.environ) == before


def test_jobconfig_is_frozen():
    from pathlib import Path

    from engine.config import JobConfig

    cfg = JobConfig(job_dir=Path("/tmp/job"))
    with pytest.raises(FrozenInstanceError):
        cfg.job_dir = Path("/tmp/other")  # type: ignore[misc]


def test_llm_secret_hidden_from_repr():
    from pathlib import Path

    from engine.config import JobConfig, LLMConfig

    cfg = JobConfig(
        job_dir=Path("/tmp/job"),
        llm=LLMConfig(base_url="https://api.example", api_key="sk-super-secret", model="m"),
    )
    assert "sk-super-secret" not in repr(cfg)
    assert cfg.llm is not None
    assert cfg.llm.api_key == "sk-super-secret"
