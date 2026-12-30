"""clean-dark — the default theme (plan section-5 example name).

Deep slate background, near-white titles, sky-blue accent. High contrast for
projector viewing; the accent carries hierarchy without busy chrome.
"""
from __future__ import annotations

from pptx.dml.color import RGBColor

from engine.themes.base import Theme

CLEAN_DARK = Theme(
    name="clean-dark",
    background=RGBColor(0x0F, 0x17, 0x2A),  # slate-900
    title_color=RGBColor(0xF8, 0xFA, 0xFC),  # slate-50
    body_color=RGBColor(0xE2, 0xE8, 0xF0),  # slate-200
    accent_color=RGBColor(0x38, 0xBD, 0xF8),  # sky-400
    muted_color=RGBColor(0x94, 0xA3, 0xB8),  # slate-400
    # CJK-first font stacks: Microsoft YaHei on Windows/Office, macOS
    # PowerPoint substitutes PingFang SC. Both render 中文 natively.
    title_font="Microsoft YaHei",
    body_font="Microsoft YaHei",
)
