"""Render preview decks from the WP-7 test fixture for operator review.

No LLM involved: the renderer is pure. Frames come from a real corpus job
(Master Predicate Logic, d660cd98) so image slides show real content.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
OUT = Path("/Users/lovelves/Documents/tudou/videonote-preview")
FIXTURE = REPO / "engine/tests/fixtures/slides_valid.json"
FRAMES_SRC = None  # resolved below via docker volume copy

from engine.pptx_render import render_deck  # noqa: E402
from engine.slides import SlidesSpec  # noqa: E402


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)

    # Gather frames referenced by the fixture from the running worker volume.
    spec_raw = json.loads(FIXTURE.read_text())
    refs = sorted(
        {s["image"] for s in spec_raw["slides"] if s.get("image")}
    )
    work = OUT / "_work"
    frames_dir = work / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    job_frames = subprocess.run(
        ["docker", "compose", "-f", str(REPO / "docker-compose.yml"),
         "exec", "-T", "worker", "sh",
         "-c", "ls /data/jobs/d660cd981ebc494c9907da59383a0477/gen/frames/"],
        capture_output=True, text=True, check=True,
    ).stdout.split()
    available = set(job_frames)
    for ref in refs:
        name = Path(ref).name
        if name in available:
            subprocess.run(
                ["docker", "compose", "-f", str(REPO / "docker-compose.yml"),
                 "exec", "-T", "worker", "cat",
                 f"/data/jobs/d660cd981ebc494c9907da59383a0477/gen/frames/{name}"],
                stdout=open(frames_dir / name, "wb"), check=True,
            )
        else:
            print(f"WARN fixture ref {ref} not in corpus frames; slide degrades to text")

    # Render both themes.
    for theme in ("clean-dark", "paper-light"):
        spec_raw["theme"] = theme
        spec = SlidesSpec.model_validate(spec_raw)
        out = OUT / f"preview-{theme}.pptx"
        stats = render_deck(spec, work, out)
        print(f"rendered {theme}: {out} ({stats})")

    # Round-trip verify.
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE
    for theme in ("clean-dark", "paper-light"):
        prs = Presentation(str(OUT / f"preview-{theme}.pptx"))
        slides = list(prs.slides)
        images = sum(
            1 for slide in slides for shape in slide.shapes
            if shape.shape_type == MSO_SHAPE_TYPE.PICTURE
        )
        print(f"readback {theme}: {len(slides)} slides, {images} images")

    # Real note sample for quality review.
    note = subprocess.run(
        ["docker", "compose", "-f", str(REPO / "docker-compose.yml"),
         "exec", "-T", "worker", "cat",
         "/data/jobs/d660cd981ebc494c9907da59383a0477/gen/note.md"],
        capture_output=True, text=True, check=True,
    ).stdout
    (OUT / "sample-note-master-predicate-logic.md").write_text(note)
    print(f"wrote sample note ({len(note)} chars)")

    shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
