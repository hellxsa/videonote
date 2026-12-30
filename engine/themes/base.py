"""The Theme dataclass (kept separate from ``engine.themes.__init__`` so the
palette modules can import it without a circular import)."""
from __future__ import annotations

from dataclasses import dataclass

from pptx.dml.color import RGBColor


@dataclass(frozen=True)
class Theme:
    """One built-in theme: colors, fonts, accent bar geometry.

    A theme is DATA only (palette + fonts + accent-bar size). Per-layout
    font sizes and box geometry live in ``engine.pptx_render`` — they are
    layout constants shared by both themes, not theme choices.
    """

    name: str
    background: RGBColor
    title_color: RGBColor
    body_color: RGBColor
    accent_color: RGBColor
    muted_color: RGBColor
    title_font: str
    body_font: str
    # Accent bar (title/section/quote slides): width and thickness in inches.
    accent_bar_w: float = 1.2
    accent_bar_h: float = 0.055
