"""Draw a shared-domain board and project screen input to its coordinates."""

from dataclasses import dataclass
from functools import lru_cache
from math import cos, pi

import pygame

from reversi_ex.application.match import MoveApplied
from reversi_ex.domain import BoardTopology, Cell, Color, Coordinate, Position, opponent

from . import palette
from .widgets import Skin


def column_name(column: int) -> str:
    label = ""
    while column >= 0:
        column, digit = divmod(column, 26)
        label = chr(ord("A") + digit) + label
        column -= 1
    return label


def square_name(square: Coordinate) -> str:
    return f"{column_name(square[0])}{square[1] + 1}"


@lru_cache(maxsize=24)
def board_preview(position: Position, size: tuple[int, int]) -> pygame.Surface:
    image = pygame.Surface(size)
    image.fill(palette.BACKGROUND)
    geometry = BoardGeometry.fit(position.topology, image.get_rect())
    image.blit(board_grid(position.topology.width, position.topology.height, geometry.tile), geometry.rect)
    for index, stone in enumerate(position.stones):
        bounds = geometry.bounds(position.topology.coordinates(index))
        if position.topology.wall_mask[index]:
            pygame.draw.rect(image, palette.PANEL, bounds)
        elif stone != Cell.EMPTY:
            color = palette.LIGHT_STONE if stone == Cell.WHITE else "#151A20"
            pygame.draw.circle(image, color, bounds.center, max(1, geometry.tile // 3))
    return image


@dataclass(frozen=True, slots=True)
class BoardGeometry:
    topology: BoardTopology
    rect: pygame.Rect
    tile: int

    @classmethod
    def fit(cls, topology: BoardTopology, area: pygame.Rect) -> "BoardGeometry":
        tile = min(area.width // topology.width, area.height // topology.height)
        rect = pygame.Rect(0, 0, tile * topology.width, tile * topology.height)
        rect.center = area.center
        return cls(topology, rect, tile)

    def square_at(self, point: tuple[int, int]) -> Coordinate | None:
        if self.rect.collidepoint(point):
            x, y = point
            square = (x - self.rect.x) // self.tile, (y - self.rect.y) // self.tile
            if self.topology.contains(square):
                return square
        return None

    def bounds(self, square: Coordinate) -> pygame.Rect:
        x, y = square
        return pygame.Rect(self.rect.x + x * self.tile, self.rect.y + y * self.tile, self.tile, self.tile)


@dataclass(frozen=True, slots=True)
class MoveAnimation:
    event: MoveApplied
    opened_ms: int
    placement_ms: int = 120
    flip_ms: int = 200
    stagger_ms: int = 18

    def delay(self, coordinate: Coordinate) -> int:
        x, y = self.event.move.coordinate
        return min(6, max(abs(coordinate[0] - x), abs(coordinate[1] - y)) - 1) * self.stagger_ms

    def finished(self, now_ms: int, topology: BoardTopology) -> bool:
        delay = max((self.delay(topology.coordinates(index)) for index in self.event.move.flipped_indices), default=0)
        return now_ms - self.opened_ms >= self.placement_ms + self.flip_ms + delay


@lru_cache(maxsize=24)
def stone_image(color: Color, radius: int) -> pygame.Surface:
    """Cache the shaded stones at each tile size, with room for their shadow."""
    surface = pygame.Surface((radius * 2 + 12, radius * 2 + 12), pygame.SRCALPHA)
    x, y = surface.get_rect().center
    pygame.draw.circle(surface, (4, 13, 22, 105), (x + 1, y + 4), radius + 1)
    pygame.draw.circle(surface, (4, 13, 22, 150), (x + 1, y + 3), radius)

    if color is Cell.BLACK:
        edge, base, shine = (8, 13, 19), (20, 26, 34), (58, 72, 83)
    else:
        edge, base, shine = (121, 138, 142), (211, 213, 208), (255, 252, 242)
    pygame.draw.circle(surface, edge, (x, y), radius)
    pygame.draw.circle(surface, base, (x, y - 1), radius - 1)
    for band in range(radius - 2, 0, -1):
        weight = (1 - band / radius) ** 0.6
        tone = tuple(round(low + (high - low) * weight) for low, high in zip(base, shine))
        center = (x - round((radius - band) * 0.22), y - 1 - round((radius - band) * 0.36))
        pygame.draw.circle(surface, tone, center, band)
    return surface


def draw_stone(
    surface: pygame.Surface, color: Color, radius: int, center: tuple[int, int], *, compression: float = 1,
) -> None:
    image = stone_image(color, radius)
    if compression < 1:
        image = pygame.transform.smoothscale(image, (image.width, max(3, round(image.height * compression))))
    surface.blit(image, image.get_rect(center=center))


@lru_cache(maxsize=8)
def board_grid(width: int, height: int, tile: int) -> pygame.Surface:
    grid = pygame.Surface((width * tile, height * tile))
    grid.fill(palette.BOARD)
    for row in range(height):
        for column in range(width):
            if (row + column) % 2:
                pygame.draw.rect(grid, "#143F47", (column * tile, row * tile, tile, tile))
    for column in range(width):
        x = column * tile
        pygame.draw.line(grid, palette.BOARD_LINE, (x, 0), (x, grid.height))
    for row in range(height):
        y = row * tile
        pygame.draw.line(grid, palette.BOARD_LINE, (0, y), (grid.width, y))
    if (width, height) == (8, 8):
        for column, row in ((2, 2), (6, 2), (2, 6), (6, 6)):
            pygame.draw.circle(grid, palette.BOARD_EDGE, (column * tile, row * tile), 3)
    return grid


def draw_board(
    surface: pygame.Surface, skin: Skin, geometry: BoardGeometry, position: Position, *,
    legal: frozenset[Coordinate] = frozenset(), last: Coordinate | None = None, focus: Coordinate | None = None,
    animation: MoveAnimation | None = None, now_ms: int = 0,
) -> None:
    rect, tile = geometry.rect, geometry.tile
    topology = position.topology
    frame = rect.inflate(66, 58)
    pygame.draw.rect(surface, "#132337", frame, border_radius=14)
    pygame.draw.rect(surface, palette.SEPARATOR, frame, width=1, border_radius=14)
    pygame.draw.rect(surface, "#0B1422", rect.inflate(10, 10), border_radius=4)
    surface.blit(board_grid(topology.width, topology.height, tile), rect)
    pygame.draw.rect(surface, palette.BOARD_EDGE, rect, width=1)

    for column in range(topology.width):
        center = geometry.bounds((column, 0)).centerx
        skin.text(surface, column_name(column), (center, rect.y - 15), size=15, color=palette.TEXT_MUTED, align="center")
    for row in range(topology.height):
        center = geometry.bounds((0, row)).centery
        skin.text(surface, str(row + 1), (rect.x - 17, center), size=15, color=palette.TEXT_MUTED, align="center")

    hover = geometry.square_at(skin.pointer)
    flipped = frozenset(animation.event.move.flipped_indices) if animation else frozenset()
    elapsed = now_ms - animation.opened_ms if animation else 0
    radius = max(3, round(tile * 0.38))
    for index, raw_cell in enumerate(position.stones):
        coordinate = topology.coordinates(index)
        bounds = geometry.bounds(coordinate)
        center = bounds.center
        if topology.wall_mask[index]:
            pygame.draw.rect(surface, palette.PANEL, bounds.inflate(-4, -4), border_radius=5)
        elif raw_cell != Cell.EMPTY:
            color = Cell(raw_cell)
            compression = 1.0
            if animation and index in flipped:
                progress = max(0.0, min(1.0, (elapsed - animation.placement_ms - animation.delay(coordinate)) / animation.flip_ms))
                color = opponent(color) if progress < 0.5 else color
                compression = max(0.08, abs(cos(pi * progress)))
            if animation and coordinate == animation.event.move.coordinate and elapsed < animation.placement_ms:
                progress = max(0.0, elapsed / animation.placement_ms)
                center = (center[0], center[1] - round(8 * (1 - progress)))
                draw_stone(surface, color, max(3, round(radius * (1.12 - 0.12 * progress))), center)
            else:
                draw_stone(surface, color, radius, center, compression=compression)
        elif coordinate in legal:
            pygame.draw.circle(surface, palette.ACCENT if coordinate == hover else "#548E99", center, 5)
        if coordinate == last:
            pygame.draw.circle(surface, palette.ACCENT, center, max(4, radius // 3), width=2)
        if coordinate == focus or (coordinate == hover and coordinate in legal):
            pygame.draw.rect(surface, palette.ACCENT, bounds.inflate(-5, -5), width=2, border_radius=6)
