"""Layout and formatting shared by the standard play and study views."""

from collections.abc import Iterable

import pygame

from reversi_ex.ai.profiles import EX_EXPERIMENTAL_VERSION, DifficultyId, EngineId, EngineProfile
from reversi_ex.ai.result import EngineResult
from reversi_ex.domain import Cell, Color, Position, count_discs

from . import palette
from .board_view import draw_stone, square_name
from .widgets import Skin, panel

BOARD_AREA = pygame.Rect(92, 114, 576, 550)
WIDE_BOARD_AREA = pygame.Rect(210, 170, 860, 494)
MINIMAP_AREA = pygame.Rect(43, 679, 75, 43)
WIDE_MINIMAP_AREA = pygame.Rect(63, 614, 90, 69)
SIDE = (723, 100, 505, 618)
SIDE_LEFT = 744
SIDE_RIGHT = 1207
DIFFICULTY_LABELS = dict(zip(DifficultyId, ("Very Easy", "Easy", "Normal", "Hard", "Very Hard", "MASTER")))
ENGINE_LABELS = {EngineId.EX: "EX", EngineId.EGAROUCID: "Egaroucid"}


def color_label(skin: Skin, color: Color) -> str:
    return skin.language("黒", "Black") if color is Cell.BLACK else skin.language("白", "White")


def profile_label(profile: EngineProfile) -> str:
    engine = "EX v5" if profile.engine_version == EX_EXPERIMENTAL_VERSION else ENGINE_LABELS[profile.engine_id]
    return f"{engine}  /  {DIFFICULTY_LABELS[profile.difficulty_id]}"


def outcome_label(skin: Skin, score: int) -> str:
    if score > 0:
        return skin.language("勝ち確定", "Win proven")
    if score < 0:
        return skin.language("負け確定", "Loss proven")
    return skin.language("引分け確定", "Draw proven")


def evaluation_label(skin: Skin, result: EngineResult, score: int | None) -> str:
    if score is None:
        return skin.language("未計算", "Not evaluated")
    if result.value_kind == "win_draw_loss":
        return outcome_label(skin, score)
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
        number = str(count)
        number_size = 27 if count >= 1000 else 34
        label_width = 152 - skin.font(number_size, True).size(number)[0]
        skin.text(surface, color_label(skin, color), (x + 47, 182), size=16, bold=True,
                  align="midleft", width=label_width)
        skin.text(surface, number, (x + 209, 182), size=number_size, bold=True, align="midright")
        skin.text(surface, owner, (x + 17, 209), size=15, color=palette.TEXT_MUTED, width=195)


def draw_compact_scores(surface: pygame.Surface, skin: Skin, position: Position, active: Color | None) -> None:
    counts = count_discs(position)
    for index, (color, count) in enumerate(((Cell.BLACK, counts.black), (Cell.WHITE, counts.white))):
        x = 325 + 150 * index
        rect = pygame.Rect(x, 97, 143, 43)
        panel(surface, rect, color=palette.CONTROL_HOVER if color is active else palette.BACKGROUND)
        if color is active:
            pygame.draw.rect(surface, palette.ACCENT, rect, width=1, border_radius=14)
        draw_stone(surface, color, 10, (x + 17, 119))
        number = str(count)
        number_size = 17 if count >= 1000 else 19
        label_width = 96 - skin.font(number_size, True).size(number)[0]
        label = color_label(skin, color)
        if skin.font(14, False).size(label)[0] > label_width and skin.language_id == "en":
            label = label[0]
        skin.text(surface, label, (x + 31, 118), size=14, align="midleft", width=label_width)
        skin.text(surface, number, (x + 133, 118), size=number_size, bold=True, align="midright")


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
