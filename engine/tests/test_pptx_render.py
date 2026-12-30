"""Renderer tests (WP-7): fixture slides.json per layout -> deck.pptx,
round-trip readback (slide count, titles/bullets text, embedded images,
speaker notes), theme whitelist, the degrade path, and the 20-slide perf
box. Real python-pptx files, real Pillow image reads, no LLM, no network.
"""
from __future__ import annotations

import time
from pathlib import Path

import pytest
from PIL import Image
from pptx import Presentation
from pptx.util import Emu

from engine.pptx_render import render_deck
from engine.slides import SlidesSpec, validate_slides_text
from engine.themes import THEME_NAMES, get_theme

FIXTURES = Path(__file__).parent / "fixtures"

# 13.333 x 7.5in in EMU — the 16:9 contract.
SLIDE_W_EMU = int(13.333 * 914400)
SLIDE_H_EMU = int(7.5 * 914400)


def _make_jpeg(path: Path, size=(640, 360), color=(30, 90, 160)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, "JPEG")
    return path


@pytest.fixture()
def gen_dir(tmp_path) -> Path:
    """A scratch gen/ with the two frames the valid fixture references."""
    gen = tmp_path / "gen"
    _make_jpeg(gen / "frames" / "frame_00_06.jpg")
    _make_jpeg(gen / "frames" / "frame_00_12.jpg", size=(1280, 720), color=(160, 60, 30))
    return gen


def _spec_from_fixture(gen: Path) -> SlidesSpec:
    text = (FIXTURES / "slides_valid.json").read_text(encoding="utf-8")
    refs = [f"frames/{p.name}" for p in sorted((gen / "frames").glob("*.jpg"))]
    spec, errors = validate_slides_text(text, refs)
    assert errors == []
    return spec


def _read_back(deck_path: Path) -> Presentation:
    return Presentation(str(deck_path))


# ---------------------------------------------------------------------------
# Round-trip: every layout renders and reads back.
# ---------------------------------------------------------------------------


def test_valid_fixture_renders_roundtrip(gen_dir, tmp_path):
    spec = _spec_from_fixture(gen_dir)
    out = tmp_path / "deck.pptx"
    stats = render_deck(spec, gen_dir, out)

    assert out.is_file() and out.stat().st_size > 0
    assert stats.slide_count == 6
    assert stats.images_placed == 2  # image-right + image-full
    assert stats.images_degraded == []

    prs = _read_back(out)
    assert abs(prs.slide_width - SLIDE_W_EMU) < 2000
    assert abs(prs.slide_height - SLIDE_H_EMU) < 2000
    assert len(prs.slides) == 6

    texts = []
    images = 0
    notes = 0
    for slide in prs.slides:
        for shape in slide.shapes:
            if shape.shape_type == 13:  # PICTURE
                images += 1
            if shape.has_text_frame and shape.text_frame.text.strip():
                texts.append(shape.text_frame.text)
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame.text.strip():
            notes += 1
    joined = "\n".join(texts)
    # Titles and bullets survive the round trip.
    assert "测试视频：谓词逻辑入门" in joined
    assert "命题逻辑的局限" in joined
    assert "整句话被当成一个字母" in joined
    assert "紧凑、精确、没有废话" in joined
    assert images == 2
    assert notes == 1  # the bullets slide carries the only notes


def test_every_layout_renders(gen_dir, tmp_path):
    layouts = ["title", "bullets", "image-right", "image-full", "section", "quote"]
    spec = SlidesSpec.model_validate(
        {
            "title": "全版式",
            "theme": "clean-dark",
            "slides": [
                {"layout": layout, "title": f"页 {layout}", "bullets": ["要点一"]}
                for layout in layouts
            ],
        }
    )
    out = tmp_path / "all.pptx"
    stats = render_deck(spec, gen_dir, out)
    assert stats.slide_count == 6
    prs = _read_back(out)
    assert len(prs.slides) == 6
    for i, slide in enumerate(prs.slides):
        # The quote layout renders the QUOTE text (bullets), not the slide
        # title label — everything else carries its title.
        expected = "要点一" if layouts[i] == "quote" else f"页 {layouts[i]}"
        assert any(
            shape.has_text_frame and expected in shape.text_frame.text
            for shape in slide.shapes
        )


def test_image_full_cover_crops_to_slide(gen_dir, tmp_path):
    spec = SlidesSpec.model_validate(
        {
            "title": "全屏",
            "theme": "clean-dark",
            "slides": [{"layout": "image-full", "title": "图", "image": "frames/frame_00_06.jpg"}],
        }
    )
    out = tmp_path / "full.pptx"
    render_deck(spec, gen_dir, out)
    prs = _read_back(out)
    pics = [s for s in prs.slides[0].shapes if s.shape_type == 13]
    assert len(pics) == 1
    pic = pics[0]
    # Cover: the shape spans the whole slide; excess is cropped, not shown.
    assert pic.width == Emu(SLIDE_W_EMU)
    assert pic.height == Emu(SLIDE_H_EMU)
    assert (pic.crop_left or 0) >= 0 or (pic.crop_top or 0) >= 0


def test_image_right_preserves_aspect(gen_dir, tmp_path):
    # A non-16:9 source must not be distorted: contained in the box.
    _make_jpeg(gen_dir / "frames" / "tall.jpg", size=(300, 900), color=(10, 200, 10))
    spec = SlidesSpec.model_validate(
        {
            "title": "比例",
            "theme": "clean-dark",
            "slides": [
                {"layout": "image-right", "title": "图", "image": "frames/tall.jpg"}
            ],
        }
    )
    out = tmp_path / "aspect.pptx"
    render_deck(spec, gen_dir, out)
    prs = _read_back(out)
    pic = [s for s in prs.slides[0].shapes if s.shape_type == 13][0]
    aspect = pic.width / pic.height
    assert 300 / 900 - 0.01 <= aspect <= 300 / 900 + 0.01


# ---------------------------------------------------------------------------
# Degrade path (plan WP-7 unit box): ref valid but file gone -> text page.
# ---------------------------------------------------------------------------


def test_missing_image_degrades_not_fails(gen_dir, tmp_path):
    spec = SlidesSpec.model_validate(
        {
            "title": "降级",
            "theme": "clean-dark",
            "slides": [
                {
                    "layout": "image-right",
                    "title": "缺图页",
                    "bullets": ["文字保留"],
                    "image": "frames/gone.jpg",
                },
                {
                    "layout": "image-full",
                    "title": "缺全屏图页",
                    "image": "frames/gone2.jpg",
                },
            ],
        }
    )
    out = tmp_path / "degrade.pptx"
    stats = render_deck(spec, gen_dir, out)

    # Degrade, NOT fail: both slides exist, images dropped.
    assert stats.slide_count == 2
    assert stats.images_placed == 0
    assert stats.images_degraded == ["frames/gone.jpg", "frames/gone2.jpg"]

    prs = _read_back(out)
    assert len(prs.slides) == 2
    for slide in prs.slides:
        assert not any(s.shape_type == 13 for s in slide.shapes)
    texts = "\n".join(
        s.text_frame.text for s in prs.slides[0].shapes if s.has_text_frame
    )
    assert "文字保留" in texts and "缺图页" in texts


def test_traversal_ref_degrades(gen_dir, tmp_path):
    """An image ref escaping gen/ (validation should have caught it, but
    the renderer must never read outside gen/) degrades like a missing file."""
    spec = SlidesSpec.model_validate(
        {
            "title": "穿越",
            "theme": "clean-dark",
            "slides": [
                {"layout": "image-right", "title": "x", "image": "../../etc/passwd"}
            ],
        }
    )
    out = tmp_path / "trav.pptx"
    stats = render_deck(spec, gen_dir, out)
    assert stats.slide_count == 1
    assert stats.images_placed == 0


# ---------------------------------------------------------------------------
# Themes + perf box.
# ---------------------------------------------------------------------------


def test_theme_whitelist():
    assert set(THEME_NAMES) == {"clean-dark", "paper-light"}
    for name in THEME_NAMES:
        theme = get_theme(name)
        assert theme.name == name
    assert get_theme(None).name == "clean-dark"  # default
    with pytest.raises(ValueError):
        get_theme("neon-green")


def test_render_20_slides_under_10s(gen_dir, tmp_path):
    slides = [{"layout": "title", "title": "二十页压测"}]
    for i in range(19):
        if i % 4 == 0:
            slides.append({"layout": "section", "title": f"章节 {i}"})
        elif i % 4 == 1:
            slides.append(
                {
                    "layout": "bullets",
                    "title": f"要点页 {i}",
                    "bullets": [
                        f"要点 {j}：这是一条比较长的要点文本，用来增加体积"
                        for j in range(6)
                    ],
                }
            )
        elif i % 4 == 2:
            slides.append(
                {
                    "layout": "image-right",
                    "title": f"配图页 {i}",
                    "bullets": ["短要点一", "短要点二"],
                    "image": "frames/frame_00_06.jpg",
                }
            )
        else:
            slides.append(
                {
                    "layout": "quote",
                    "title": f"金句 {i}",
                    "bullets": ["一句有分量的引语"],
                    "time_ref": i * 30,
                }
            )
    spec = SlidesSpec.model_validate(
        {"title": "二十页压测", "theme": "paper-light", "slides": slides}
    )
    out = tmp_path / "big.pptx"
    started = time.monotonic()
    stats = render_deck(spec, gen_dir, out)
    elapsed = time.monotonic() - started

    assert stats.slide_count == 20
    assert len(_read_back(out).slides) == 20
    # The plan WP-7 perf box: 20 pages < 10 seconds.
    assert elapsed < 10.0, f"render took {elapsed:.2f}s"
