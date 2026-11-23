"""Draw and navigate the study's retained evaluation series."""

import pygame

from reversi_ex.analysis.series import EvaluationSeries

from . import palette
from .widgets import Button, Skin


def draw_graph(
    surface: pygame.Surface, skin: Skin, area: pygame.Rect,
    series: tuple[EvaluationSeries, ...], node_count: int, selected: int, select,
) -> None:
    pygame.draw.rect(surface, palette.BACKGROUND, area, border_radius=6)
    colors = (palette.ACCENT, "#e4ad68")
    points = tuple(point for item in series for point in item.points)
    if not points:
        skin.text(surface, skin.language("未計算", "No points yet"), area.center,
                  size=16, color=palette.TEXT_MUTED, align="center")
        return
    plot = area.inflate(-16, -14)
    plot.width -= 42
    plot.x += 42
    scale = max(1, *(abs(point.value) for point in points))
    steps = max(1, node_count - 1)

    def graph_x(index: int) -> int:
        return plot.left + index * (plot.width - 1) // steps

    pygame.draw.line(surface, palette.EDGE, (plot.left, plot.centery), (plot.right, plot.centery))
    for value, y in ((scale, plot.top), (0, plot.centery), (-scale, plot.bottom - 12)):
        skin.text(surface, str(value), (plot.left - 5, y), size=12, align="topright", color=palette.TEXT_MUTED)
    if selected < node_count:
        cursor = graph_x(selected)
        pygame.draw.line(surface, palette.EDGE, (cursor, plot.top), (cursor, plot.bottom))
    for item, color in zip(series, colors):
        previous = None
        for point in item.points:
            x = graph_x(point.index)
            y = plot.centery - point.value * (plot.height // 2 - 3) // scale
            if previous is not None and point.index == previous[0] + 1:
                pygame.draw.line(surface, color, previous[1], (x, y), 2)
            pygame.draw.circle(surface, color, (x, y), 3)
            previous = point.index, (x, y)
    columns = {}
    for point in points:
        columns[graph_x(point.index)] = point.node_id
    ordered = sorted(columns)
    for index, x in enumerate(ordered):
        left = plot.left if index == 0 else (ordered[index - 1] + x) // 2 + 1
        right = plot.right if index == len(ordered) - 1 else (x + ordered[index + 1]) // 2 + 1
        board_node = columns[x]
        skin.buttons.append(Button(
            f"research-graph-{board_node}", pygame.Rect(left, plot.top, right - left, plot.height),
            lambda node_id=board_node: select(node_id),
        ))
