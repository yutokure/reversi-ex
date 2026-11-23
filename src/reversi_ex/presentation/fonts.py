"""Bundled typography for the source tree and the Windows distribution."""

import sys
from functools import lru_cache
from pathlib import Path

import pygame


@lru_cache(maxsize=24)
def _load_font(bundle_root: str | None, size: int, bold: bool) -> pygame.font.Font:
    root = Path(bundle_root) if bundle_root is not None else Path(__file__).resolve().parents[3]
    path = root / "assets" / "fonts" / "BIZUDPGothic-Regular.ttf"
    font = pygame.font.Font(path, size)
    font.bold = bold
    return font


def get_font(size: int, *, bold: bool = False) -> pygame.font.Font:
    """Return a shared font in pixels after pygame.font.init(). Treat it as read-only."""
    bundle_root = getattr(sys, "_MEIPASS", None)
    font = _load_font(bundle_root, size, bold)
    try:
        # pygame invalidates existing Font objects when its font module quits.
        font.get_height()
    except pygame.error:
        _load_font.cache_clear()
        return _load_font(bundle_root, size, bold)
    return font
