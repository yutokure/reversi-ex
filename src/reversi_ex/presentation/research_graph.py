"""Draw and navigate the study's retained evaluation series."""

from collections.abc import Callable

import pygame

from reversi_ex.analysis.series import EvaluationSeries
from reversi_ex.study.document import StudyNode

from . import palette
from .widgets import Button, Skin


def move_numbers(line: tuple[StudyNode, ...]) -> tuple[int, ...]:
    """Count placements, keeping a forced pass at the preceding move number."""
    number = 0
    result = []
    for node in line:
        number += node.move is not None
        result.append(number)
    return tuple(result)


def draw_graph(
    surface: pygame.Surface, skin: Skin, area: pygame.Rect,
    series: tuple[EvaluationSeries, ...], line: tuple[StudyNode, ...], selected: int,
    select: Callable[[int], None], *, start: int = 0, end: int | None = None, visible: bool = True,
) -> None:
    pygame.draw.rect(surface, palette.BACKGROUND, area, border_radius=6)
    end = len(line) if end is None else min(end, len(line))
    if start >= end:
        return
    displayed = tuple(tuple(point for point in item.points if start <= point.index < end)
                      for item in series) if visible else ()
    points = tuple(point for group in displayed for point in group)
    scale = max((abs(point.value) for point in points), default=1) or 1
    labels = (
        (skin.language("勝", "Win"), skin.language("分", "Draw"), skin.language("負", "Loss"))
        if series and series[0].unit == "wdl" else (str(scale), "0", str(-scale))
    )
    axis_font = skin.font(12, False)
    plot = area.inflate(-16, -12)
    axis_width = max(36, max(axis_font.size(label)[0] for label in labels) + 6)
    plot.left += axis_width
    plot.width -= axis_width
    plot.height -= axis_font.get_linesize() + 4
    if plot.width < 2 or plot.height < 8:
        return

    def graph_x(index: int) -> int:
        return plot.left + (index - start) * (plot.width - 1) // max(1, end - start - 1)

    def graph_y(value: int) -> int:
        return plot.centery - value * (plot.height // 2 - 3) // scale

    pygame.draw.line(surface, palette.EDGE, (plot.left, plot.centery), (plot.right - 1, plot.centery))
    if points:
        for label, y in zip(labels, (plot.top, plot.centery, plot.bottom - axis_font.get_height())):
            skin.text(surface, label, (plot.left - 5, y), size=12, align="topright",
                      color=palette.TEXT_MUTED)
    else:
        message = (skin.language("未計算", "No points yet") if visible
                   else skin.language("評価は非表示です", "Evaluation hidden"))
        skin.text(surface, message, plot.center, size=14, color=palette.TEXT_MUTED, align="center")

    evaluated = {point.index for point in points}
    for group, color in zip(displayed, (palette.ACCENT, "#e4ad68")):
        previous = None
        for point in group:
            x, y = graph_x(point.index), graph_y(point.value)
            if previous is not None and point.index == previous.index + 1:
                pygame.draw.line(surface, color, (graph_x(previous.index), graph_y(previous.value)), (x, y), 2)
            pygame.draw.circle(surface, color, (x, y), 3)
            previous = point

    # The chart coordinates are line indices. Controls always use persistent node IDs.
    columns = {}
    cursor = None
    for index in range(start, end):
        x = graph_x(index)
        columns.setdefault(x, index)
        if line[index].node_id == selected:
            cursor = index
            columns[x] = index
        if index not in evaluated:
            pygame.draw.line(surface, palette.TEXT_DIM, (x, plot.bottom - 4), (x, plot.bottom - 1))
    if cursor is not None:
        x = graph_x(cursor)
        pygame.draw.line(surface, palette.LIGHT_STONE, (x, plot.top), (x, plot.bottom), 2)

    numbers = move_numbers(line)
    tick_count = min(end - start, max(1, plot.width // 56))
    for tick in range(tick_count):
        index = start + tick * (end - start - 1) // max(1, tick_count - 1)
        x = graph_x(index)
        skin.text(surface, str(numbers[index]), (x, plot.bottom + 2), size=12,
                  align="midtop", color=palette.TEXT_MUTED)
    xs = tuple(columns)
    for column, x in enumerate(xs):
        index = columns[x]
        left = plot.left if column == 0 else (xs[column - 1] + x) // 2 + 1
        right = plot.right if column == len(xs) - 1 else (x + xs[column + 1]) // 2 + 1
        node_id = line[index].node_id
        key = f"research-graph-{node_id}"
        hitbox = pygame.Rect(left, plot.top, right - left, plot.height)
        skin.buttons.append(Button(key, hitbox, lambda identity=node_id: select(identity)))
        if skin.focus == key or hitbox.collidepoint(skin.pointer):
            pygame.draw.rect(surface, palette.FOCUS, hitbox, width=2 if skin.focus == key else 1)
            skin.text(surface, str(numbers[index]), (x, plot.top + 2), size=12,
                      align="midtop", color=palette.LIGHT_STONE)
