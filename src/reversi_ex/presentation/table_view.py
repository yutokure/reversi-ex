"""Layout and formatting shared by the standard play and study views."""

from collections.abc import Iterable

import pygame

from reversi_ex.ai.profiles import EX_EXPERIMENTAL_VERSION, EX_NATIVE_VERSION, DifficultyId, EngineId, EngineProfile
from reversi_ex.ai.result import EngineResult
from reversi_ex.domain import Cell, Color, Position, count_discs

from . import palette
from .board_view import draw_stone, square_name
from .widgets import Skin, distribute, panel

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
    engine = {EX_EXPERIMENTAL_VERSION: "EX v5", EX_NATIVE_VERSION: "EX v6"}.get(
        profile.engine_version, ENGINE_LABELS[profile.engine_id],
    )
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
    black: str, white: str, area: pygame.Rect,
) -> None:
    counts = count_discs(position)
    for rect, (color, count, owner) in zip(distribute(area, 2, gap=10), (
        (Cell.BLACK, counts.black, black), (Cell.WHITE, counts.white, white),
    )):
        x, y = rect.topleft
        panel(surface, rect, color=palette.CONTROL_HOVER if color is active else palette.BACKGROUND)
        if color is active:
            pygame.draw.rect(surface, palette.ACCENT, rect, width=1, border_radius=14)
        draw_stone(surface, color, 13, (x + 25, y + 28))
        number = str(count)
        number_size = 27 if count >= 1000 else 34
        label_width = rect.width - 74 - skin.font(number_size, True).size(number)[0]
        skin.text(surface, color_label(skin, color), (x + 47, y + 27), size=16, bold=True,
                  align="midleft", width=label_width)
        skin.text(surface, number, (rect.right - 17, y + 27), size=number_size, bold=True, align="midright")
        skin.text(surface, owner, (x + 17, y + 54), size=15, color=palette.TEXT_MUTED, width=rect.width - 31)


def draw_compact_scores(
    surface: pygame.Surface, skin: Skin, position: Position, active: Color | None, area: pygame.Rect,
) -> None:
    counts = count_discs(position)
    for rect, (color, count) in zip(distribute(area, 2), ((Cell.BLACK, counts.black), (Cell.WHITE, counts.white))):
        x = rect.x
        panel(surface, rect, color=palette.CONTROL_HOVER if color is active else palette.BACKGROUND)
        if color is active:
            pygame.draw.rect(surface, palette.ACCENT, rect, width=1, border_radius=14)
        draw_stone(surface, color, 10, (x + 17, rect.centery))
        number = str(count)
        number_size = 17 if count >= 1000 else 19
        label_width = rect.width - 47 - skin.font(number_size, True).size(number)[0]
        label = color_label(skin, color)
        if skin.font(14, False).size(label)[0] > label_width and skin.language_id == "en":
            label = label[0]
        skin.text(surface, label, (x + 31, rect.centery), size=14, align="midleft", width=label_width)
        skin.text(surface, number, (rect.right - 10, rect.centery), size=number_size, bold=True, align="midright")


def draw_recent(
    surface: pygame.Surface, skin: Skin, moves: Iterable[tuple[int, Color, tuple[int, int]]],
    area: pygame.Rect,
) -> None:
    skin.text(surface, skin.language("直近の着手", "Recent moves"), area.topleft, size=16, bold=True)
    moves = tuple(moves)
    if not moves:
        skin.text(surface, skin.language("最初の着手を待っています", "Waiting for the opening move"),
                  (area.x, area.y + 38), size=18, color=palette.TEXT_MUTED)
    for index, (number, color, coordinate) in enumerate(moves):
        y = area.y + 28 + index * 35
        pygame.draw.line(surface, palette.SEPARATOR, (area.left, y), (area.right, y))
        skin.text(surface, str(number).zfill(2), (area.left + 2, y + 7), size=15, color=palette.TEXT_DIM)
        draw_stone(surface, color, 7, (area.left + 63, y + 17))
        skin.text(surface, color_label(skin, color), (area.left + 86, y + 5), size=16, color=palette.TEXT_MUTED)
        skin.text(surface, square_name(coordinate), (area.right - 4, y + 4), size=18, bold=True, align="topright")
