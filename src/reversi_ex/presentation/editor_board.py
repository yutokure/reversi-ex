"""The editor canvas uses the shared square projection and stone artwork."""

from functools import lru_cache

import pygame

from reversi_ex.domain import Cell, Coordinate, Position
from reversi_ex.editor import BoardDraft

from . import palette
from .board_view import BoardGeometry, draw_stone

_TILE_COLORS = {Cell.EMPTY: palette.BOARD, Cell.BLACK: "#111923", Cell.WHITE: "#F3F2E9", Cell.WALL: "#657284"}
_MIN_EDIT_TILE = 20
_MAX_ZOOM_TILE = 144


@lru_cache(maxsize=64)
def board_thumbnail(position: Position, size: tuple[int, int] = (64, 40)) -> pygame.Surface:
    topology = position.topology
    pixels = pygame.Surface((topology.width, topology.height))
    for index, stone in enumerate(position.stones):
        cell = Cell.WALL if topology.wall_mask[index] else Cell(stone)
        pixels.set_at(topology.coordinates(index), _TILE_COLORS[cell])
    scale = min(size[0] / pixels.width, size[1] / pixels.height)
    dimensions = max(1, round(pixels.width * scale)), max(1, round(pixels.height * scale))
    return pygame.transform.scale(pixels, dimensions)


class EditorBoard:
    def __init__(self, draft: BoardDraft, area: pygame.Rect) -> None:
        self.draft = draft
        self.area = area
        self._size = (0, 0)
        self._tile = 0
        self._origin = area.topleft

    @property
    def geometry(self) -> BoardGeometry:
        topology = self.draft.position.topology
        size = topology.width, topology.height
        if size != self._size:
            self.fit()
        width, height = size
        return BoardGeometry(topology, pygame.Rect(*self._origin, width * self._tile, height * self._tile), self._tile)

    def fit(self) -> None:
        topology = self.draft.position.topology
        fitted = BoardGeometry.fit(topology, self.area)
        self._size = topology.width, topology.height
        self._tile = fitted.tile
        self._origin = fitted.rect.topleft

    def square_at(self, point: tuple[int, int]) -> Coordinate | None:
        return self.geometry.square_at(point) if self.area.collidepoint(point) else None

    def _place(self, x: int, y: int) -> None:
        width, height = self._size
        area = self.area
        width *= self._tile
        height *= self._tile
        self._origin = (
            max(area.right - width, min(x, area.left)) if width > area.width else area.centerx - width // 2,
            max(area.bottom - height, min(y, area.top)) if height > area.height else area.centery - height // 2,
        )

    def pan(self, delta: tuple[int, int]) -> None:
        rect = self.geometry.rect
        self._place(rect.x + delta[0], rect.y + delta[1])

    def zoom(self, point: tuple[int, int], steps: int) -> None:
        geometry = self.geometry
        minimum = BoardGeometry.fit(geometry.topology, self.area).tile
        target = round(geometry.tile * 1.28 ** max(-8, min(steps, 8)))
        self._zoom_at(point, max(minimum, min(target, _MAX_ZOOM_TILE)))

    def _zoom_at(self, point: tuple[int, int], tile: int) -> None:
        geometry = self.geometry
        x, y = point
        relative_x = (x - geometry.rect.x) / geometry.tile
        relative_y = (y - geometry.rect.y) / geometry.tile
        self._tile = tile
        self._place(round(x - relative_x * tile), round(y - relative_y * tile))

    def edit_at(self, square: Coordinate) -> bool:
        """Spend the first press zooming an overview in for precise editing."""
        geometry = self.geometry
        if geometry.tile >= _MIN_EDIT_TILE:
            return True
        self._zoom_at(geometry.bounds(square).center, _MIN_EDIT_TILE + 4)
        return False

    def reveal(self, square: Coordinate) -> None:
        bounds = self.geometry.bounds(square)
        fitted = bounds.clamp(self.area)
        self.pan((fitted.x - bounds.x, fitted.y - bounds.y))

    def draw(self, surface: pygame.Surface, pointer: tuple[int, int], paint: Cell,
             focus: Coordinate | None, resize: tuple[int, int] | None) -> None:
        geometry = self.geometry
        tile = geometry.tile
        visible = geometry.rect.clip(self.area)
        hover = self.square_at(pointer)
        preview = hover if tile >= _MIN_EDIT_TILE and not self.draft.painting else None
        clip = surface.get_clip()
        surface.set_clip(clip.clip(self.area))
        if visible:
            left = (visible.left - geometry.rect.left) // tile
            top = (visible.top - geometry.rect.top) // tile
            right = (visible.right - geometry.rect.left - 1) // tile
            bottom = (visible.bottom - geometry.rect.top - 1) // tile
            for y in range(top, bottom + 1):
                for x in range(left, right + 1):
                    square = x, y
                    bounds = geometry.bounds(square)
                    self._draw_square(surface, bounds, square, pointer_hover=square == preview, paint=paint)
                    if resize is not None and (x >= resize[0] or y >= resize[1]):
                        pygame.draw.line(surface, "#F0A885", bounds.bottomleft, bounds.topright, width=2)
                    if square == focus or square == hover:
                        pygame.draw.rect(surface, palette.ACCENT, bounds, width=2)
        surface.set_clip(clip)

    def _draw_square(self, surface: pygame.Surface, bounds: pygame.Rect, square: Coordinate, *,
                     pointer_hover: bool, paint: Cell) -> None:
        cell = self.draft.cell_at(square)
        x, y = square
        fill = palette.BOARD if (x + y) % 2 == 0 else "#143F47"
        pygame.draw.rect(surface, fill, bounds)
        pygame.draw.rect(surface, palette.BOARD_LINE, bounds, width=1)
        if cell is Cell.WALL:
            pygame.draw.rect(surface, _TILE_COLORS[cell], bounds.inflate(-2, -2), border_radius=3)
        elif cell is not Cell.EMPTY:
            radius = max(2, round(bounds.width * 0.36))
            if bounds.width >= _MIN_EDIT_TILE:
                draw_stone(surface, cell, radius, bounds.center)
            else:
                pygame.draw.circle(surface, _TILE_COLORS[cell], bounds.center, radius)
        if pointer_hover:
            inset = bounds.inflate(-6, -6)
            if paint in (Cell.EMPTY, Cell.WALL):
                pygame.draw.rect(surface, _TILE_COLORS[paint] if paint is Cell.WALL else palette.ACCENT,
                                 inset, width=2, border_radius=4)
            else:
                pygame.draw.circle(surface, _TILE_COLORS[paint], inset.center, inset.width // 2, width=2)
