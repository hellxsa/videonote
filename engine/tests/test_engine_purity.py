"""WP-0 gate, strengthened by WP-1: importing the engine must not mutate
global state.

Three guarantees, checked in a fresh subprocess with an empty cwd and a
network guard installed before any engine import:

1. ``os.environ`` is byte-identical before and after importing engine plus
   every facade and vendored module;
2. no file is created in the cwd (the vendored upstream code used to mkdir
   ``logs/``, ``config/`` etc. at import/call time — neutralized, see
   engine/VENDOR.md);
3. no network connection is opened (socket connect/DNS are trapped and raise).

The in-process WP-0 tests (frozen JobConfig, secret repr) stay below.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

# Runs in a child process: trap network, snapshot env + cwd files, import
# everything, report what changed. Any trapped network call raises and makes
# the child exit non-zero with the traceback on stderr.
GUARD_CHILD = """
import json
import os
import socket
import sys

def _blocked(*args, **kwargs):
    raise OSError("network access during engine import is forbidden")

socket.socket.connect = _blocked
socket.socket.connect_ex = _blocked
socket.create_connection = _blocked
socket.getaddrinfo = _blocked

before_env = dict(os.environ)
before_files = set(os.listdir("."))

import engine
import engine.config
import engine.errors
import engine.download
import engine.transcribe
import engine.frames
import engine.notes
import engine.llm_base
import engine.slides
import engine.pptx_render
import engine.themes
import engine.themes.base
import engine.themes.clean_dark
import engine.themes.paper_light
import engine.vendor
import engine.vendor.downloaders.base
import engine.vendor.downloaders.common
import engine.vendor.downloaders.partial
import engine.vendor.downloaders.share_cache
import engine.vendor.downloaders.bilibili_segment
import engine.vendor.downloaders.bilibili_dm_patch
import engine.vendor.downloaders.bilibili_downloader
import engine.vendor.downloaders.bilibili_subtitle
import engine.vendor.downloaders.youtube_downloader
import engine.vendor.downloaders.youtube_subtitle
import engine.vendor.downloaders.generic_downloader
import engine.vendor.downloaders.local_downloader
import engine.vendor.transcriber.base
import engine.vendor.transcriber.whisper
import engine.vendor.transcriber.whisper_models
import engine.vendor.transcriber.groq
import engine.vendor.transcriber.audio_preprocess
import engine.vendor.gpt.base
import engine.vendor.gpt.gpt_factory
import engine.vendor.gpt.universal_gpt
import engine.vendor.gpt.prompt
import engine.vendor.gpt.prompt_builder
import engine.vendor.gpt.request_chunker
import engine.vendor.gpt.provider.OpenAI_compatible_provider
import engine.vendor.utils.logger
import engine.vendor.utils.json_store
import engine.vendor.utils.url_parser
import engine.vendor.utils.url_safety
import engine.vendor.utils.media_source
import engine.vendor.utils.video_reader
import engine.vendor.utils.env_checker
import engine.vendor.utils.openai_client
import engine.vendor.models.audio_model
import engine.vendor.models.gpt_model
import engine.vendor.models.model_config
import engine.vendor.models.notes_model
import engine.vendor.models.transcriber_model
import engine.vendor.enmus.note_enums
import engine.vendor.exceptions.task
import engine.vendor.decorators.timeit
import engine.vendor.services.media_plan
import engine.export
import engine.export.exporter

after_env = dict(os.environ)
after_files = set(os.listdir("."))

print(json.dumps({
    "env_changed": before_env != after_env,
    "files_created": sorted(after_files - before_files),
}))
"""


def test_import_engine_and_facades_have_no_side_effects(tmp_path):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    proc = subprocess.run(
        [sys.executable, "-c", GUARD_CHILD],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert proc.returncode == 0, f"engine import had side effects:\n{proc.stderr}"
    report = json.loads(proc.stdout)
    assert report["env_changed"] is False, "importing engine mutated os.environ"
    assert report["files_created"] == [], (
        f"importing engine created files in cwd: {report['files_created']}"
    )


def test_import_engine_does_not_mutate_env():
    before = dict(os.environ)
    import engine  # noqa: F401
    import engine.config  # noqa: F401
    assert dict(os.environ) == before


def test_jobconfig_is_frozen():
    from engine.config import JobConfig

    cfg = JobConfig(job_dir=Path("/tmp/job"))
    with pytest.raises(FrozenInstanceError):
        cfg.job_dir = Path("/tmp/other")  # type: ignore[misc]


def test_llm_secret_hidden_from_repr():
    from engine.config import JobConfig, LLMConfig

    cfg = JobConfig(
        job_dir=Path("/tmp/job"),
        llm=LLMConfig(base_url="https://api.example", api_key="sk-super-secret", model="m"),
    )
    assert "sk-super-secret" not in repr(cfg)
    assert cfg.llm is not None
    assert cfg.llm.api_key == "sk-super-secret"


def test_groq_secret_hidden_from_repr():
    from engine.config import GroqConfig, JobConfig

    cfg = JobConfig(
        job_dir=Path("/tmp/job"),
        groq=GroqConfig(api_key="gsk-super-secret"),
    )
    assert "gsk-super-secret" not in repr(cfg)
    assert cfg.groq is not None
    assert cfg.groq.api_key == "gsk-super-secret"


def test_jobconfig_path_derivation():
    from engine.config import JobConfig

    cfg = JobConfig(job_dir=Path("/tmp/job"))
    assert cfg.raw_dir == Path("/tmp/job/raw")
    assert cfg.gen_dir == Path("/tmp/job/gen")
    assert cfg.whisper_model_dir == Path("/tmp/job/models/whisper")

    shared = JobConfig(job_dir=Path("/tmp/job"), model_dir=Path("/shared/models"))
    assert shared.whisper_model_dir == Path("/shared/models/whisper")
