"""Layout in logical window points shared by drawing and hit testing."""

from dataclasses import dataclass
from functools import lru_cache

import pygame

from .table_view import BOARD_AREA, MINIMAP_AREA, SIDE, WIDE_BOARD_AREA, WIDE_MINIMAP_AREA
from .widgets import CANVAS_SIZE, distribute, split_layout


@dataclass(frozen=True, slots=True)
class WorkspaceLayout:
    board: pygame.Rect
    info: pygame.Rect
    summary: pygame.Rect
    overview: pygame.Rect
    camera_top: int
    history: pygame.Rect
    panel_page: bool


def toolbar_controls(width: int) -> tuple[pygame.Rect, ...]:
    """Six primary destinations, display settings, then a new match."""
    left = min(310, width - 850)
    new_match = pygame.Rect(width - 214, 20, 162, 44)
    toolbar_width = new_match.left - 9 - left
    navigation, settings = split_layout((left, 20, toolbar_width, 44), toolbar_width - 143, gap=7)
    return (*distribute(navigation, 6, gap=7), settings, new_match)


@lru_cache(maxsize=24)
def workspace_layout(
    size: tuple[int, int] = CANVAS_SIZE, *, compact: bool, info_open: bool, adaptive: bool,
) -> WorkspaceLayout:
    width, height = size
    panel_page = adaptive and compact and info_open
    history = pygame.Rect(51, height - 71, width - 103, 51)
    summary = pygame.Rect(51, 91, width - 103, 59)
    panel_width = min(900, width - 102) if panel_page else min(660, max(505, width * 505 // 1280))
    panel_x = (width - panel_width) // 2 if panel_page else width - 52 - panel_width
    info = pygame.Rect(panel_x, 100, panel_width, history.top - 11 - 100)
    if size == CANVAS_SIZE:
        board = BOARD_AREA if info_open and not panel_page else WIDE_BOARD_AREA
        overview = MINIMAP_AREA if info_open and not panel_page else WIDE_MINIMAP_AREA
        return WorkspaceLayout(board, info if panel_page else pygame.Rect(SIDE), summary, overview, 688, history,
                               panel_page)

    camera_top = history.top - 41
    if not info_open or panel_page:
        board = pygame.Rect(0, 170, min(1200, width - 110), camera_top - 194)
        board.centerx = width // 2
    else:
        board = pygame.Rect(92, 114, info.x - 147, camera_top - 138)
    overview = pygame.Rect(43, camera_top - 9, 75, 43)
    return WorkspaceLayout(board, info, summary, overview, camera_top, history, panel_page)
