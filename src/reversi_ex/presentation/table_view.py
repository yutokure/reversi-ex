"""Layout and formatting shared by the standard play and study views."""

from collections.abc import Iterable

import pygame

from reversi_ex.ai.profiles import DifficultyId, EngineId, EngineProfile
from reversi_ex.ai.result import EngineResult
from reversi_ex.domain import Cell, Color, Position, count_discs

from . import palette
from .board_view import draw_stone, square_name
from .widgets import Skin, panel

BOARD_AREA = pygame.Rect(92, 114, 576, 576)
SIDE = (723, 100, 505, 618)
SIDE_LEFT = 744
SIDE_RIGHT = 1207
DIFFICULTY_LABELS = dict(zip(DifficultyId, ("Very Easy", "Easy", "Normal", "Hard", "Very Hard", "MASTER")))
ENGINE_LABELS = {EngineId.EX: "EX", EngineId.EGAROUCID: "Egaroucid"}


def color_label(skin: Skin, color: Color) -> str:
    return skin.language("黒", "Black") if color is Cell.BLACK else skin.language("白", "White")


def profile_label(profile: EngineProfile) -> str:
    return f"{ENGINE_LABELS[profile.engine_id]}  /  {DIFFICULTY_LABELS[profile.difficulty_id]}"


def evaluation_label(skin: Skin, result: EngineResult, score: int | None) -> str:
    if score is None:
        return skin.language("未計算", "Not evaluated")
    units = {
        "ex_points": ("EX pt", "EX pt"),
        "egaroucid_disc_difference": ("石差・Egaroucid方式", "discs · Egaroucid"),
        "terminal_disc_difference": ("確定石差・実石数", "discs · actual, final"),
        "confirmed_disc_difference": ("確定石差・実石数", "discs · actual, exact"),
        "exact_disc_difference": ("確定石差・実石数", "discs · actual, exact"),
    }
    unit = units.get(result.value_kind)
    description = skin.language(*unit) if unit else result.value_kind
    return f"{score:+d} {description}"


def draw_scores(
    surface: pygame.Surface, skin: Skin, position: Position, *, active: Color | None,
    black: str, white: str,
) -> None:
    counts = count_discs(position)
    for x, color, count, owner in (
        (SIDE_LEFT, Cell.BLACK, counts.black, black),
        (SIDE_LEFT + 236, Cell.WHITE, counts.white, white),
    ):
        rect = pygame.Rect(x, 155, 226, 89)
        panel(surface, rect, color=palette.CONTROL_HOVER if color is active else palette.BACKGROUND)
        if color is active:
            pygame.draw.rect(surface, palette.ACCENT, rect, width=1, border_radius=14)
        draw_stone(surface, color, 13, (x + 25, 183))
        skin.text(surface, color_label(skin, color), (x + 47, 170), bold=True)
        skin.text(surface, str(count), (x + 209, 161), size=34, bold=True, align="topright")
        skin.text(surface, owner, (x + 17, 209), size=15, color=palette.TEXT_MUTED, width=195)


def draw_recent(
    surface: pygame.Surface, skin: Skin, moves: Iterable[tuple[int, Color, tuple[int, int]]],
) -> None:
    skin.text(surface, skin.language("直近の着手", "RECENT MOVES"), (SIDE_LEFT, 469), size=16, bold=True)
    moves = tuple(moves)
    if not moves:
        skin.text(surface, skin.language("最初の着手を待っています", "Waiting for the opening move"),
                  (SIDE_LEFT, 507), size=18, color=palette.TEXT_MUTED)
    for index, (number, color, coordinate) in enumerate(moves):
        y = 497 + index * 35
        pygame.draw.line(surface, palette.SEPARATOR, (SIDE_LEFT, y), (SIDE_RIGHT, y))
        skin.text(surface, str(number).zfill(2), (SIDE_LEFT + 2, y + 7), size=15, color=palette.TEXT_DIM)
        draw_stone(surface, color, 7, (SIDE_LEFT + 50, y + 17))
        skin.text(surface, color_label(skin, color), (SIDE_LEFT + 72, y + 5), size=16, color=palette.TEXT_MUTED)
        skin.text(surface, square_name(coordinate), (SIDE_RIGHT - 4, y + 4), size=18, bold=True, align="topright")
