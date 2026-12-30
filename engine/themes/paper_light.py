"""paper-light — the light theme for bright rooms / printed review.

Warm paper background, near-black titles, amber accent. Same geometry as
clean-dark (themes are palette + fonts only), so layouts are identical.
"""
from __future__ import annotations

from pptx.dml.color import RGBColor

from engine.themes.base import Theme

PAPER_LIGHT = Theme(
    name="paper-light",
    background=RGBColor(0xFD, 0xFD, 0xFB),  # warm paper
    title_color=RGBColor(0x11, 0x18, 0x27),  # gray-900
    body_color=RGBColor(0x37, 0x41, 0x51),  # gray-700
    accent_color=RGBColor(0xB4, 0x53, 0x09),  # amber-700
    muted_color=RGBColor(0x6B, 0x72, 0x80),  # gray-500
    title_font="Microsoft YaHei",
    body_font="Microsoft YaHei",
)
