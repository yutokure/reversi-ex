"""The editor canvas uses the shared square projection and stone artwork."""

from functools import lru_cache

import pygame

from reversi_ex.domain import Cell, Coordinate, Position
from reversi_ex.editor import BoardDraft

from . import palette
from .board_view import (
    OVERVIEW_COLORS, board_overview, draw_board_stone, draw_grid, draw_minimap, draw_square_cursor, draw_wall,
)
from .camera import MIN_INTERACTION_TILE, BoardCamera, BoardGeometry


@lru_cache(maxsize=64)
def board_thumbnail(position: Position, size: tuple[int, int] = (64, 40)) -> pygame.Surface:
    width, height = position.topology.width, position.topology.height
    scale = min(size[0] / width, size[1] / height)
    return board_overview(position, (max(1, round(width * scale)), max(1, round(height * scale))))


class EditorBoard:
    def __init__(self, draft: BoardDraft, area: pygame.Rect) -> None:
        self.draft = draft
        self.area = area
        self.minimap_area = pygame.Rect(0, 0, 0, 0)
        self._camera = BoardCamera(area, draft.position.topology)

    @property
    def camera(self) -> BoardCamera:
        self._camera.configure(self.area, self.draft.position.topology)
        return self._camera

    @property
    def geometry(self) -> BoardGeometry:
        return self.camera.geometry

    def fit(self) -> None:
        self.camera.fit()

    def square_at(self, point: tuple[int, int]) -> Coordinate | None:
        return self.camera.square_at(point)

    def pan(self, delta: tuple[int, int]) -> None:
        self.camera.pan(delta)

    def zoom(self, point: tuple[int, int], steps: int) -> None:
        self.camera.zoom(point, steps)

    def edit_at(self, square: Coordinate) -> bool:
        """Spend the first press zooming an overview in for precise editing."""
        return self.camera.activate_at(square)

    def reveal(self, square: Coordinate) -> None:
        self.camera.reveal(square)

    @staticmethod
    def _shows_minimap(geometry: BoardGeometry) -> bool:
        return geometry.tile < MIN_INTERACTION_TILE or geometry.visible_rect != geometry.rect

    def use_minimap(self, point: Coordinate) -> bool:
        camera = self.camera
        geometry = camera.geometry
        if not self._shows_minimap(geometry):
            return False
        if geometry.tile >= MIN_INTERACTION_TILE:
            return camera.minimap_click(point, self.minimap_area)
        minimap = camera.minimap_rect(self.minimap_area)
        if not minimap.collidepoint(point):
            return False
        x, y = point
        topology = geometry.topology
        camera.show_last(((x - minimap.x) * topology.width // minimap.width,
                          (y - minimap.y) * topology.height // minimap.height))
        return True

    def draw(self, surface: pygame.Surface, pointer: tuple[int, int], paint: Cell,
             focus: Coordinate | None, resize: tuple[int, int] | None) -> None:
        camera = self.camera
        geometry = camera.geometry
        hover = geometry.square_at(pointer)
        preview = hover if geometry.tile >= MIN_INTERACTION_TILE and not self.draft.painting else None
        painting = self.draft.painting
        clip = surface.get_clip()
        board_clip = clip.clip(geometry.visible_rect)
        cells = geometry.visible_cells(board_clip)
        surface.set_clip(board_clip)
        try:
            draw_grid(surface, geometry, cells, stars=False)
            for y in range(cells.top, cells.bottom):
                for x in range(cells.left, cells.right):
                    square = x, y
                    bounds = geometry.bounds(square)
                    cell = self.draft.cell_at(square)
                    self._draw_square(surface, bounds, cell, pointer_hover=square == preview, paint=paint)
                    if painting and cell is not self.draft.position.cell_at(square):
                        pygame.draw.rect(surface, palette.ACCENT_SOFT, bounds.inflate(-2, -2), width=1)
                    if resize is not None and (x >= resize[0] or y >= resize[1]):
                        pygame.draw.line(surface, palette.DANGER, bounds.bottomleft, bounds.topright, width=2)
                    if square == hover or square == focus:
                        draw_square_cursor(surface, bounds, focused=square == focus, hovered=square == hover)
        finally:
            surface.set_clip(clip)
        if self._shows_minimap(geometry) and self.minimap_area:
            draw_minimap(surface, camera, self.draft.position, self.minimap_area)

    def _draw_square(self, surface: pygame.Surface, bounds: pygame.Rect, cell: Cell, *,
                     pointer_hover: bool, paint: Cell) -> None:
        if cell is Cell.WALL:
            draw_wall(surface, bounds, OVERVIEW_COLORS[cell])
        elif cell is not Cell.EMPTY:
            radius = max(1, round(bounds.width * 0.36))
            draw_board_stone(surface, cell, bounds.width, radius, bounds.center)
        if pointer_hover:
            inset = bounds.inflate(-6, -6)
            if paint in (Cell.EMPTY, Cell.WALL):
                pygame.draw.rect(surface, OVERVIEW_COLORS[paint] if paint is Cell.WALL else palette.ACCENT,
                                 inset, width=2, border_radius=4)
            else:
                pygame.draw.circle(surface, OVERVIEW_COLORS[paint], inset.center, inset.width // 2, width=2)
