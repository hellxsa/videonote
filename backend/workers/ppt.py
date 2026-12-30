"""PPT stage: GENERATING_NOTE -> GENERATING_PPT (WP-7).

Calls the engine facade ``engine.slides.generate_slides`` (gen/note.md +
video title + frame timeline text + the available-frames list -> validated
slides.json through the gateway LLM, with the shared null-content choke
point from engine.llm_base), renders ``gen/deck.pptx`` with
``engine.pptx_render`` and registers TWO artifacts:

- SLIDES_JSON ``gen/slides.json`` (application/json) — the intermediate
  contract (plan section 5), useful on its own and the resume marker;
- PPTX ``gen/deck.pptx`` (OOXML presentation mime) — the download artifact;
  the API serves it with an attachment disposition. Its meta carries the
  cost baseline (gateway tokens incl. the reasoning split, llm calls, LLM
  wall time, render wall time, model, slide count, theme, degraded image
  refs) — same spirit as the NOTE_MD meta (WP-6 precedent).

Idempotency/resume (kickoff decision #4):

- valid slides.json + non-empty, python-pptx-openable deck.pptx -> SKIP
  everything (no LLM, no render); upsert both artifact rows;
- valid slides.json + missing/corrupt deck.pptx -> RENDER ONLY (no LLM
  call); upsert both rows;
- neither -> full path (LLM -> slides.json -> render).

A corrupt deck.pptx is detected by opening it with python-pptx in a try
(cheap integrity check). An INVALID slides.json (schema violation) is
treated as absent: the full path regenerates it (the facade's own
retry-once-with-feedback happens inside one run; a file-level invalid means
a crash-window leftover, and regenerating is the safe recovery).

note.md is the slides INPUT (kickoff decision #1): missing/empty -> the
stable code ``note_missing`` (engine.errors.NoteMissingError). The stage
never falls back to the raw transcript.

DB discipline mirrors the note stage: no session held while the LLM runs;
cancel checked at facade boundaries; terminal-status guard wins over
artifact registration (a job cancelled mid-LLM gets no deck artifact).
"""
from __future__ import annotations

import json
import logging
import threading
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.app import db as db_mod
from backend.app.models import Artifact, ArtifactKind, Job
from backend.workers.common import TERMINAL_STATUSES, upsert_artifact
from backend.workers.note import NOTE_MD_NAME
from engine.config import JobConfig
from engine.errors import LLMNotConfiguredError
from engine.pptx_render import RenderStats, render_deck
from engine.slides import (
    SlidesResult,
    SlidesSpec,
    available_frame_refs,
    generate_slides,
    validate_slides_text,
)
from engine.vendor.exceptions.task import check_cancel
from engine.vendor.utils.json_store import write_text_atomic

logger = logging.getLogger(__name__)

SLIDES_JSON_NAME = "slides.json"
SLIDES_JSON_MIME = "application/json"
PPTX_NAME = "deck.pptx"
PPTX_MIME = (
    "application/vnd.openxmlformats-officedocument.presentationml.presentation"
)


def stage_ppt(job_id: str, cfg: JobConfig, cancel_event: threading.Event) -> None:
    """Run the ppt stage. Any exception -> the runner marks FAILED."""
    slides_path = cfg.gen_dir / SLIDES_JSON_NAME
    deck_path = cfg.gen_dir / PPTX_NAME

    with db_mod.SessionLocal() as session:
        job = session.get(Job, job_id)
        if job is None:
            logger.warning("ppt stage: job %s not found; nothing to do", job_id)
            return
        frames_meta = _load_frames_meta(session, job_id)
        title = job.title or ""
        frame_refs = available_frame_refs(frames_meta, cfg.gen_dir)
        spec = _load_valid_slides(slides_path, frame_refs)
        deck_ok = _deck_ok(deck_path)

        if spec is not None and job.status in TERMINAL_STATUSES:
            logger.info(
                "ppt stage: job %s is %s; nothing to do", job_id, job.status.value
            )
            return
        if spec is not None and deck_ok:
            # Full skip: valid slides.json + intact deck on disk.
            logger.info("ppt stage: job %s deck already on disk; skipping", job_id)
            _finish_cached_ppt(session, job, cfg, spec)
            session.commit()
            check_cancel(cancel_event)
            return

    if spec is not None and not deck_ok:
        # RENDER ONLY: the LLM output survived the crash window; re-render.
        logger.info(
            "ppt stage: job %s has valid slides.json but no intact deck; "
            "rendering only (no LLM call)",
            job_id,
        )
        check_cancel(cancel_event)
        stats = render_deck(spec, cfg.gen_dir, deck_path)
        check_cancel(cancel_event)
        _register(
            job_id=job_id,
            cfg=cfg,
            spec=spec,
            stats=stats,
            slides_path=slides_path,
            deck_path=deck_path,
            meta_source="render_only",
        )
        return

    # Full path: LLM -> slides.json -> render.
    if cfg.llm is None:
        # Stable, recorded failure — never a crash, never a silent skip.
        raise LLMNotConfiguredError(
            "LLM 网关未配置：需要 VNS_LLM_BASE_URL 与 VNS_LLM_API_KEY"
        )

    # Engine run OUTSIDE any DB session (never hold a connection during long
    # work — WP-3 lesson). One un-chunked call; cancellation lands at the
    # facade boundaries.
    check_cancel(cancel_event)
    result = generate_slides(
        cfg,
        cfg.gen_dir / NOTE_MD_NAME,
        frames_meta,
        cancel_event,
        title=title,
    )
    # Cancel may have landed during the LLM run: an interrupted run must NOT
    # write slides.json/deck.pptx or register artifacts.
    check_cancel(cancel_event)

    write_text_atomic(
        slides_path, json.dumps(_spec_dump(result.spec), ensure_ascii=False, indent=2)
    )
    stats = render_deck(result.spec, cfg.gen_dir, deck_path)
    check_cancel(cancel_event)

    _register(
        job_id=job_id,
        cfg=cfg,
        spec=result.spec,
        stats=stats,
        slides_path=slides_path,
        deck_path=deck_path,
        meta_source="llm",
        result=result,
    )
    logger.info(
        "ppt stage: job %s complete (%d slides, %s tokens, llm %.1fs, render %.2fs)",
        job_id,
        stats.slide_count,
        result.completion_tokens,
        result.wall_time_s,
        stats.wall_time_s,
    )


def _spec_dump(spec: SlidesSpec) -> dict:
    """Canonical slides.json content for the artifact file."""
    return spec.model_dump(mode="json", exclude_none=True)


def _load_valid_slides(slides_path: Path, frame_refs: list[str]) -> SlidesSpec | None:
    """The on-disk slides.json as a validated spec, or None.

    None covers: missing, unreadable, unparseable, schema-invalid, or an
    image ref outside the current available-frames list. All of those mean
    "no usable slides on disk" -> the full path regenerates.
    """
    try:
        text = slides_path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    if not text.strip():
        return None
    spec, errors = validate_slides_text(text, frame_refs)
    if spec is None:
        logger.info(
            "ppt stage: on-disk slides.json invalid (%s); regenerating",
            "; ".join(errors[:3]),
        )
        return None
    return spec


def _deck_ok(deck_path: Path) -> bool:
    """Cheap integrity check: non-empty AND openable by python-pptx."""
    try:
        if deck_path.stat().st_size == 0:
            return False
    except OSError:
        return False
    try:
        from pptx import Presentation

        Presentation(str(deck_path))  # parses the package; corrupt -> raises
        return True
    except Exception:  # noqa: BLE001 — any open failure means "corrupt"
        logger.info("ppt stage: deck.pptx failed the integrity check; re-rendering")
        return False


def _load_frames_meta(session: Session, job_id: str) -> dict | None:
    """The FRAMES artifact's meta, or None (audio-only jobs)."""
    row = session.scalar(
        select(Artifact).where(
            Artifact.job_id == job_id, Artifact.kind == ArtifactKind.FRAMES
        )
    )
    if row is None:
        return None
    meta = row.meta if isinstance(row.meta, dict) else {}
    frames = meta.get("frames")
    if not isinstance(frames, list) or not frames:
        return None
    return meta


def _finish_cached_ppt(
    session: Session, job: Job, cfg: JobConfig, spec: SlidesSpec
) -> None:
    """Skip path: slides.json + deck.pptx are on disk and valid.

    Refresh both artifact rows (a row that vanished with the crash window is
    recreated, with cached-source metadata; an existing row keeps its rich
    stats meta — overwrite=False) and the status message.
    """
    slides_path = cfg.gen_dir / SLIDES_JSON_NAME
    deck_path = cfg.gen_dir / PPTX_NAME
    upsert_artifact(
        session,
        job.id,
        ArtifactKind.SLIDES_JSON,
        slides_path.resolve(),
        SLIDES_JSON_MIME,
        slides_path.stat().st_size,
        {"slides": len(spec.slides), "theme": spec.theme, "source": "cached"},
        overwrite=False,
    )
    upsert_artifact(
        session,
        job.id,
        ArtifactKind.PPTX,
        deck_path.resolve(),
        PPTX_MIME,
        deck_path.stat().st_size,
        {
            "slides": len(spec.slides),
            "theme": spec.theme,
            "source": "cached",
        },
        overwrite=False,
    )
    if not job.status_message.startswith("deck generated"):
        job.status_message = (
            f"deck generated ({len(spec.slides)} slides, theme {spec.theme})"
        )[:512]


def _register(
    *,
    job_id: str,
    cfg: JobConfig,
    spec: SlidesSpec,
    stats: RenderStats,
    slides_path: Path,
    deck_path: Path,
    meta_source: str,
    result: SlidesResult | None = None,
) -> None:
    """Register both artifacts + the status message (terminal guard wins).

    The files are on disk BEFORE this runs: a crash between the two
    self-heals through the skip path's upserts on the next run.
    """
    with db_mod.SessionLocal() as session:
        job = session.get(Job, job_id)
        if job is None:
            return
        if job.status in TERMINAL_STATUSES:
            # The API cancelled (or a concurrent runner failed) the job while
            # the LLM/render ran: the terminal row wins; no artifacts, no message.
            logger.info(
                "ppt stage: job %s reached %s during the run; artifacts not registered",
                job_id,
                job.status.value,
            )
            return

        slides_meta: dict = {
            "slides": len(spec.slides),
            "theme": spec.theme,
            "source": meta_source,
        }
        pptx_meta: dict = {
            "slides": len(spec.slides),
            "theme": spec.theme,
            "source": meta_source,
            "render_time_s": round(stats.wall_time_s, 2),
        }
        if stats.images_degraded:
            pptx_meta["degraded_images"] = stats.images_degraded
        if result is not None:
            for key, value in (
                ("prompt_tokens", result.prompt_tokens),
                ("completion_tokens", result.completion_tokens),
                ("reasoning_tokens", result.reasoning_tokens),
                ("total_tokens", result.total_tokens),
            ):
                if value is not None:
                    slides_meta[key] = value
                    pptx_meta[key] = value
            pptx_meta["llm_calls"] = result.llm_calls
            pptx_meta["wall_time_s"] = round(result.wall_time_s, 1)
            if cfg.llm is not None and cfg.llm.model:
                pptx_meta["model"] = cfg.llm.model

        upsert_artifact(
            session,
            job.id,
            ArtifactKind.SLIDES_JSON,
            slides_path.resolve(),
            SLIDES_JSON_MIME,
            slides_path.stat().st_size,
            slides_meta,
        )
        upsert_artifact(
            session,
            job.id,
            ArtifactKind.PPTX,
            deck_path.resolve(),
            PPTX_MIME,
            deck_path.stat().st_size,
            pptx_meta,
        )
        job.status_message = _completion_message(spec, stats, result)[:512]
        session.commit()


def _completion_message(
    spec: SlidesSpec, stats: RenderStats, result: SlidesResult | None
) -> str:
    """'deck generated (N slides, theme X, M tokens)' (M omitted when the
    gateway reported no usage)."""
    base = f"deck generated ({len(spec.slides)} slides, theme {spec.theme}"
    if result is not None and result.completion_tokens is not None:
        return f"{base}, {result.completion_tokens} tokens)"
    return f"{base})"
