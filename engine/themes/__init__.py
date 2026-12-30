"""Built-in deck themes (WP-7): palette + fonts + the theme contract.

Two themes ship; the whitelist lives here so ``engine.slides`` validation
and ``engine.pptx_render`` share one source of truth. A theme is DATA
(colors + font families + accent geometry); per-layout font sizes and box
geometry live in ``engine.pptx_render`` (they are layout constants, not
theme choices — see that module's geometry rules for the rationale).
"""
from __future__ import annotations

from engine.themes.base import Theme
from engine.themes.clean_dark import CLEAN_DARK
from engine.themes.paper_light import PAPER_LIGHT

# Whitelist order matters only for docs; validation is membership.
THEME_NAMES: tuple[str, ...] = ("clean-dark", "paper-light")

# The default theme when the model does not choose (or the operator wants
# the house look). Matches the plan's section-5 example ("clean-dark").
DEFAULT_THEME = "clean-dark"

THEMES: dict[str, Theme] = {t.name: t for t in (CLEAN_DARK, PAPER_LIGHT)}


def get_theme(name: str | None) -> Theme:
    """Theme by name; None/empty -> the default. Unknown -> ValueError
    (validation upstream keeps this unreachable in production)."""
    key = (name or DEFAULT_THEME).strip()
    if key not in THEMES:
        raise ValueError(
            f"unknown theme {name!r}; whitelist: {', '.join(THEME_NAMES)}"
        )
    return THEMES[key]


__all__ = [
    "DEFAULT_THEME",
    "THEME_NAMES",
    "THEMES",
    "Theme",
    "get_theme",
]
