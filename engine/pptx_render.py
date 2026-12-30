"""slides.json -> deck.pptx renderer (WP-7): python-pptx, 16:9, two themes.

Input is a VALIDATED :class:`~engine.slides.SlidesSpec` (validation lives in
``engine.slides``: layout/theme whitelists, length caps, image refs against
the available-frames list). The renderer never re-validates content; it
resolves image FILES and lays slides out.

GEOMETRY RULES (16:9 = 13.333 x 7.5 in; margins 0.6 in left/right; content
width 12.133 in). Font sizes are per-layout CAPS chosen so the worst-case
schema text (title <=60 chars, <=8 bullets x <=120 chars) still fits by
construction — no autofit tricks, no dynamic resizing. CJK glyph width is
approximated as 1.0 x font size (ASCII 0.55 x); the body font size is picked
per slide from a static candidate ladder (largest that fits the box, per the
estimate). This is deterministic geometry, not content-adaptive scaling:

- title slide:      40pt bold, centered; 60 chars -> 3 lines x 40pt*1.2
                    = 2.0in inside a 2.2in box.
- bullets:          header 28pt (2 lines max); body ladder 18/16/14pt;
                    worst case 8x120 chars fits the 5.2in body at 14pt
                    (2 lines each: 8*(2*14*1.15+10pt) = 4.7in).
- image-right:      header 28pt; left column 6.0in wide, ladder 16/14/12pt;
                    image box 5.78 x 5.2in, aspect preserved (PIL header
                    read). The prompt contract keeps image slides text-light;
                    the ladder covers up to ~5 short bullets safely.
- image-full:       cover-cropped full-bleed image (crop fractions keep the
                    source aspect; no distortion), title overlay on a solid
                    theme-colored plate, 20pt.
- section divider:  36pt bold centered + accent bar; 60 chars -> 3 lines
                    x 36pt*1.2 = 1.8in inside a 2.0in box.
- quote:            ladder 28/24/20/16pt centered in a 10.93 x 3.3in box;
                    a 120-char quote fits at 28pt (5 lines x 28pt*1.3
                    = 2.5in). Attribution "—— [mm:ss]" 16pt muted.

DEGRADE (plan WP-7 unit box): an image ref that passed validation but whose
file is gone from disk (or unreadable, or outside gen/) drops the image and
keeps the slide as text — image-right renders as bullets, image-full renders
as a section divider. Degraded refs are reported in ``RenderStats``.

Speaker notes go to the slide's notes page. The engine writes no files at
import time; ``render_deck`` writes exactly one file, at the explicit path.
"""
from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, UnidentifiedImageError
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, MSO_AUTO_SIZE, PP_ALIGN
from pptx.oxml.ns import qn
from pptx.util import Inches, Pt

from engine.slides import SlideSpec, SlidesSpec
from engine.themes import Theme, get_theme

logger = logging.getLogger(__name__)

# ---- slide geometry (inches) ------------------------------------------------
SLIDE_W_IN = 13.333
SLIDE_H_IN = 7.5
MARGIN_X_IN = 0.6
CONTENT_W_IN = SLIDE_W_IN - 2 * MARGIN_X_IN  # 12.133

TITLE_Y_IN = 0.42
TITLE_H_IN = 1.05
BODY_Y_IN = 1.75
BODY_H_IN = 5.2  # down to 6.95in, 0.55in bottom breathing room

BULLETS_FULL_W_IN = CONTENT_W_IN
IMG_RIGHT_TEXT_W_IN = 6.0
IMG_RIGHT_BOX = (6.95, BODY_Y_IN, 5.78, BODY_H_IN)  # x, y, w, h

# Font-size ladders (pt), largest first — static caps per layout, see the
# module docstring for the worst-case arithmetic.
_BULLETS_LADDER = (18, 16, 14)
_IMG_TEXT_LADDER = (16, 14, 12)
_QUOTE_LADDER = (28, 24, 20, 16)

_LINE_SPACING = 1.15
_PARA_SPACE_AFTER_PT = 10.0
_CJK_WIDTH_FACTOR = 1.0
_ASCII_WIDTH_FACTOR = 0.55
_WIDE_CHAR_THRESHOLD = 0x2E80  # CJK radicals and above

# Renderer contract: (images placed, degraded image ref or None).
_Rendered = tuple[int, str | None]


@dataclass(frozen=True)
class RenderStats:
    """What one render did — feeds the PPTX artifact meta."""

    slide_count: int
    images_placed: int
    images_degraded: list[str] = field(default_factory=list)
    wall_time_s: float = 0.0


# --------------------------------------------------------------------------
# Text measurement / font fitting (deterministic, see module docstring).
# --------------------------------------------------------------------------


def _est_width_pt(text: str, font_pt: float) -> float:
    """Estimated rendered width in points (CJK ~1em, ASCII ~0.55em)."""
    units = sum(
        _CJK_WIDTH_FACTOR if ord(ch) >= _WIDE_CHAR_THRESHOLD else _ASCII_WIDTH_FACTOR
        for ch in text
    )
    return units * font_pt


def _fit_font_size(
    texts: list[str],
    width_in: float,
    height_in: float,
    ladder: tuple[int, ...],
    *,
    line_spacing: float = _LINE_SPACING,
    space_after_pt: float = _PARA_SPACE_AFTER_PT,
) -> int:
    """Largest font size (pt) whose wrapped estimate fits the box.

    Falls through to the smallest candidate when even it overflows — the
    prompt contract keeps realistic slides far above that limit; the ladder
    is the structural guard, not a guarantee for pathological input.
    """
    width_pt = width_in * 72.0
    height_pt = height_in * 72.0
    for pt in ladder:
        total = 0.0
        for i, text in enumerate(texts):
            lines = max(1, math.ceil(_est_width_pt(text, pt) / width_pt))
            total += lines * pt * line_spacing
            if i < len(texts) - 1:
                total += space_after_pt
        if total <= height_pt:
            return pt
    return ladder[-1]


# --------------------------------------------------------------------------
# Low-level drawing helpers.
# --------------------------------------------------------------------------


def _set_background(slide, theme: Theme) -> None:
    fill = slide.background.fill
    fill.solid()
    fill.fore_color.rgb = theme.background


def _style_run(run, *, font_name: str, font_pt: float, color, bold: bool = False):
    run.font.name = font_name
    run.font.size = Pt(font_pt)
    run.font.color.rgb = color
    run.font.bold = bold
    # python-pptx sets the LATIN typeface only; PowerPoint picks the CJK
    # font from a:ea. Mirror it so 中文 renders in the theme font.
    r_pr = run._r.get_or_add_rPr()
    ea = r_pr.find(qn("a:ea"))
    if ea is None:
        ea = r_pr.makeelement(qn("a:ea"), {})
        r_pr.append(ea)
    ea.set("typeface", font_name)


def _add_textbox(
    slide,
    *,
    x: float,
    y: float,
    w: float,
    h: float,
    align=PP_ALIGN.LEFT,
    anchor=MSO_ANCHOR.TOP,
) -> tuple:
    box = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h))
    tf = box.text_frame
    tf.word_wrap = True
    tf.auto_size = MSO_AUTO_SIZE.NONE
    tf.vertical_anchor = anchor
    tf.margin_left = tf.margin_right = tf.margin_top = tf.margin_bottom = 0
    return box, tf


def _add_paragraph(tf, text: str, *, first: bool, **style) -> None:
    para = tf.paragraphs[0] if first else tf.add_paragraph()
    para.alignment = style.pop("align", PP_ALIGN.LEFT)
    para.line_spacing = style.pop("line_spacing", _LINE_SPACING)
    if not first:
        para.space_after = Pt(_PARA_SPACE_AFTER_PT)
    run = para.add_run()
    run.text = text
    _style_run(run, **style)


def _add_accent_bar(slide, theme: Theme, *, y: float, centered: bool) -> None:
    w = theme.accent_bar_w
    x = (SLIDE_W_IN - w) / 2 if centered else MARGIN_X_IN
    shape = slide.shapes.add_shape(
        MSO_SHAPE.RECTANGLE,
        Inches(x),
        Inches(y),
        Inches(w),
        Inches(theme.accent_bar_h),
    )
    shape.fill.solid()
    shape.fill.fore_color.rgb = theme.accent_color
    shape.line.fill.background()


def _format_time_ref(seconds: float | None) -> str | None:
    """[mm:ss] (or [h:mm:ss] above an hour), the frames/note convention."""
    if seconds is None:
        return None
    total = int(seconds)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"[{h:02d}:{m:02d}:{s:02d}]" if h else f"[{m:02d}:{s:02d}]"


# --------------------------------------------------------------------------
# Image resolution (degrade, never fail — plan WP-7 unit box).
# --------------------------------------------------------------------------


def _resolve_image(image_ref: str | None, gen_dir: Path) -> Path | None:
    """The image file for a ref, or None when it must be degraded.

    None when: no ref, the resolved path escapes gen/ (traversal guard),
    the file is missing, or the JPEG/PNG header cannot be read.
    """
    if not image_ref:
        return None
    ref = image_ref.strip()
    if not ref:
        return None
    candidate = (gen_dir / ref).resolve()
    gen_root = gen_dir.resolve()
    if not candidate.is_relative_to(gen_root) or not candidate.is_file():
        logger.warning("幻灯片图片缺失，降级为纯文字页: %s", image_ref)
        return None
    try:
        with Image.open(candidate) as im:
            im.verify()  # header integrity only; size read happens on place
    except (UnidentifiedImageError, OSError):
        logger.warning("幻灯片图片无法读取，降级为纯文字页: %s", image_ref)
        return None
    return candidate


def _image_size(path: Path) -> tuple[int, int]:
    with Image.open(path) as im:
        return im.size


def _place_image_contained(slide, path: Path, box: tuple[float, float, float, float]):
    """Aspect-preserved contain fit, centered in the box. Returns the size."""
    box_x, box_y, box_w, box_h = box
    iw, ih = _image_size(path)
    img_aspect = iw / ih
    box_aspect = box_w / box_h
    if img_aspect > box_aspect:
        w, h = box_w, box_w / img_aspect
    else:
        h, w = box_h, box_h * img_aspect
    left = box_x + (box_w - w) / 2
    top = box_y + (box_h - h) / 2
    slide.shapes.add_picture(str(path), Inches(left), Inches(top), Inches(w), Inches(h))


def _place_image_cover(slide, path: Path) -> None:
    """Full-bleed cover: the image fills the slide, excess cropped.

    Crop fractions keep the VISIBLE source region at the slide aspect, so
    there is no distortion and no letterbox.
    """
    iw, ih = _image_size(path)
    src_aspect = iw / ih
    slide_aspect = SLIDE_W_IN / SLIDE_H_IN
    pic = slide.shapes.add_picture(
        str(path), 0, 0, Inches(SLIDE_W_IN), Inches(SLIDE_H_IN)
    )
    if src_aspect > slide_aspect:
        keep = slide_aspect / src_aspect  # fraction of width to keep
        pic.crop_left = pic.crop_right = (1.0 - keep) / 2.0
    else:
        keep = src_aspect / slide_aspect  # fraction of height to keep
        pic.crop_top = pic.crop_bottom = (1.0 - keep) / 2.0


# --------------------------------------------------------------------------
# Layout renderers. Each returns (images_placed, degraded_ref_or_None).
# --------------------------------------------------------------------------


def _render_header_title(slide, spec_slide: SlideSpec, deck_title: str, theme: Theme) -> None:
    """The 28pt slide header used by bullets / image-right layouts."""
    text = spec_slide.title or deck_title
    if not text:
        return
    _, tf = _add_textbox(
        slide, x=MARGIN_X_IN, y=TITLE_Y_IN, w=CONTENT_W_IN, h=TITLE_H_IN
    )
    _add_paragraph(
        tf,
        text,
        first=True,
        font_name=theme.title_font,
        font_pt=28,
        color=theme.title_color,
        bold=True,
    )


def _render_bullets_body(
    slide,
    spec_slide: SlideSpec,
    theme: Theme,
    *,
    x: float,
    y: float,
    w: float,
    h: float,
    ladder: tuple[int, ...],
) -> None:
    bullets = [b for b in spec_slide.bullets if b.strip()]
    if not bullets:
        return
    font_pt = _fit_font_size(bullets, w, h, ladder)
    _, tf = _add_textbox(slide, x=x, y=y, w=w, h=h)
    for i, bullet in enumerate(bullets):
        _add_paragraph(
            tf,
            f"•  {bullet.strip()}",
            first=(i == 0),
            font_name=theme.body_font,
            font_pt=font_pt,
            color=theme.body_color,
        )


def _render_title(slide, spec_slide: SlideSpec, deck_title: str, theme: Theme) -> _Rendered:
    _add_accent_bar(slide, theme, y=2.55, centered=True)
    text = spec_slide.title or deck_title
    _, tf = _add_textbox(
        slide, x=0.8, y=2.8, w=SLIDE_W_IN - 1.6, h=2.2,
        align=PP_ALIGN.CENTER, anchor=MSO_ANCHOR.MIDDLE,
    )
    if text:
        _add_paragraph(
            tf,
            text,
            first=True,
            align=PP_ALIGN.CENTER,
            font_name=theme.title_font,
            font_pt=40,
            color=theme.title_color,
            bold=True,
        )
    return 0, None


def _render_section(slide, spec_slide: SlideSpec, deck_title: str, theme: Theme) -> _Rendered:
    _add_accent_bar(slide, theme, y=2.5, centered=True)
    text = spec_slide.title or deck_title
    _, tf = _add_textbox(
        slide, x=MARGIN_X_IN, y=2.72, w=CONTENT_W_IN, h=2.0,
        align=PP_ALIGN.CENTER, anchor=MSO_ANCHOR.MIDDLE,
    )
    if text:
        _add_paragraph(
            tf,
            text,
            first=True,
            align=PP_ALIGN.CENTER,
            font_name=theme.title_font,
            font_pt=36,
            color=theme.title_color,
            bold=True,
        )
    return 0, None


def _render_quote(slide, spec_slide: SlideSpec, deck_title: str, theme: Theme) -> _Rendered:
    quote = " ".join(b.strip() for b in spec_slide.bullets if b.strip()) or spec_slide.title
    _add_accent_bar(slide, theme, y=1.65, centered=True)
    if quote:
        font_pt = _fit_font_size(
            [quote], 10.93, 3.3, _QUOTE_LADDER, line_spacing=1.3, space_after_pt=0.0
        )
        _, tf = _add_textbox(
            slide, x=1.2, y=1.95, w=10.93, h=3.3,
            align=PP_ALIGN.CENTER, anchor=MSO_ANCHOR.MIDDLE,
        )
        _add_paragraph(
            tf,
            f"「{quote}」",
            first=True,
            align=PP_ALIGN.CENTER,
            font_name=theme.body_font,
            font_pt=font_pt,
            color=theme.body_color,
        )
    stamp = _format_time_ref(spec_slide.time_ref)
    if stamp:
        _, tf = _add_textbox(
            slide, x=1.2, y=5.45, w=10.93, h=0.5, align=PP_ALIGN.CENTER
        )
        _add_paragraph(
            tf,
            f"—— {stamp}",
            first=True,
            align=PP_ALIGN.CENTER,
            font_name=theme.body_font,
            font_pt=16,
            color=theme.muted_color,
        )
    return 0, None


def _render_bullets(slide, spec_slide: SlideSpec, deck_title: str, theme: Theme) -> _Rendered:
    _render_header_title(slide, spec_slide, deck_title, theme)
    _render_bullets_body(
        slide, spec_slide, theme,
        x=MARGIN_X_IN, y=BODY_Y_IN, w=BULLETS_FULL_W_IN, h=BODY_H_IN,
        ladder=_BULLETS_LADDER,
    )
    return 0, None


def _render_image_right(
    slide, spec_slide: SlideSpec, deck_title: str, theme: Theme, gen_dir: Path
) -> _Rendered:
    image_path = _resolve_image(spec_slide.image, gen_dir)
    if image_path is None:
        # DEGRADE: keep the slide, drop the image -> full-width bullets page.
        logger.info("image-right 无可用图片，按 bullets 版式渲染: %s", spec_slide.image)
        _render_header_title(slide, spec_slide, deck_title, theme)
        _render_bullets_body(
            slide, spec_slide, theme,
            x=MARGIN_X_IN, y=BODY_Y_IN, w=BULLETS_FULL_W_IN, h=BODY_H_IN,
            ladder=_BULLETS_LADDER,
        )
        return 0, spec_slide.image
    _render_header_title(slide, spec_slide, deck_title, theme)
    _render_bullets_body(
        slide, spec_slide, theme,
        x=MARGIN_X_IN, y=BODY_Y_IN, w=IMG_RIGHT_TEXT_W_IN, h=BODY_H_IN,
        ladder=_IMG_TEXT_LADDER,
    )
    _place_image_contained(slide, image_path, IMG_RIGHT_BOX)
    return 1, None


def _render_image_full(
    slide, spec_slide: SlideSpec, deck_title: str, theme: Theme, gen_dir: Path
) -> _Rendered:
    image_path = _resolve_image(spec_slide.image, gen_dir)
    if image_path is None:
        # DEGRADE: a full-bleed image page without an image -> divider page.
        logger.info("image-full 无可用图片，按 section 版式渲染: %s", spec_slide.image)
        placed, _ = _render_section(slide, spec_slide, deck_title, theme)
        return placed, spec_slide.image  # report the degrade, not the divider's None
    _place_image_cover(slide, image_path)
    # Title on a solid plate (no transparency games): bottom-left, 20pt.
    text = spec_slide.title or ""
    if text or spec_slide.time_ref is not None:
        plate = slide.shapes.add_shape(
            MSO_SHAPE.RECTANGLE, Inches(MARGIN_X_IN), Inches(5.75), Inches(9.0), Inches(1.25)
        )
        plate.fill.solid()
        plate.fill.fore_color.rgb = theme.background
        plate.line.fill.background()
        tf = plate.text_frame
        tf.word_wrap = True
        tf.auto_size = MSO_AUTO_SIZE.NONE
        tf.vertical_anchor = MSO_ANCHOR.MIDDLE
        tf.margin_left = tf.margin_right = Inches(0.2)
        if text:
            _add_paragraph(
                tf,
                text,
                first=True,
                font_name=theme.title_font,
                font_pt=20,
                color=theme.title_color,
                bold=True,
            )
        stamp = _format_time_ref(spec_slide.time_ref)
        if stamp:
            para = tf.paragraphs[0] if not text else tf.add_paragraph()
            para.alignment = PP_ALIGN.LEFT
            run = para.add_run()
            run.text = stamp
            _style_run(run, font_name=theme.body_font, font_pt=12, color=theme.muted_color)
    return 1, None


_LAYOUT_RENDERERS = {
    "title": _render_title,
    "bullets": _render_bullets,
    "image-right": _render_image_right,
    "image-full": _render_image_full,
    "section": _render_section,
    "quote": _render_quote,
}


# --------------------------------------------------------------------------
# Public entry point.
# --------------------------------------------------------------------------


def render_deck(spec: SlidesSpec, gen_dir: Path, out_path: Path) -> RenderStats:
    """Render a validated slides spec to ``out_path``. Writes one file.

    ``gen_dir`` resolves image refs (relative to gen/, per the slides.json
    contract). Unknown themes cannot reach here (validation whitelist), but
    ``get_theme`` still fails loudly if one does.
    """
    started = time.monotonic()
    theme = get_theme(spec.theme)
    prs = Presentation()
    prs.slide_width = Inches(SLIDE_W_IN)
    prs.slide_height = Inches(SLIDE_H_IN)
    blank = prs.slide_layouts[6]

    images_placed = 0
    degraded: list[str] = []
    for spec_slide in spec.slides:
        slide = prs.slides.add_slide(blank)
        _set_background(slide, theme)
        placed, degraded_ref = _LAYOUT_RENDERERS[spec_slide.layout](
            slide, spec_slide, spec.title, theme, *(_args_for(spec_slide.layout, gen_dir))
        )
        images_placed += placed
        if degraded_ref:
            degraded.append(degraded_ref)
        if spec_slide.notes and spec_slide.notes.strip():
            slide.notes_slide.notes_text_frame.text = spec_slide.notes.strip()

    out_path.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(out_path))
    return RenderStats(
        slide_count=len(spec.slides),
        images_placed=images_placed,
        images_degraded=degraded,
        wall_time_s=time.monotonic() - started,
    )


def _args_for(layout: str, gen_dir: Path) -> tuple:
    """Extra renderer args: image layouts need gen_dir, the rest do not."""
    if layout in ("image-right", "image-full"):
        return (gen_dir,)
    return ()
