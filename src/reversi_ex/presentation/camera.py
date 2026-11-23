"""Integer board projection and view controls shared by play and editing."""

from dataclasses import dataclass

import pygame

from reversi_ex.domain import BoardTopology, Coordinate

MIN_INTERACTION_TILE = 24
_MAX_ZOOM_TILE = 144


@dataclass(frozen=True, slots=True)
class BoardGeometry:
    topology: BoardTopology
    rect: pygame.Rect
    tile: int
    viewport: pygame.Rect | None = None

    @classmethod
    def fit(cls, topology: BoardTopology, area: pygame.Rect) -> "BoardGeometry":
        tile = max(1, min(area.width // topology.width, area.height // topology.height))
        rect = pygame.Rect(0, 0, tile * topology.width, tile * topology.height)
        rect.center = area.center
        return cls(topology, rect, tile, None if area.contains(rect) else area.copy())

    @property
    def visible_rect(self) -> pygame.Rect:
        return self.rect if self.viewport is None else self.rect.clip(self.viewport)

    def visible_cells(self, clip: pygame.Rect) -> pygame.Rect:
        """Return the half-open rectangle of board coordinates intersecting the clip."""
        visible = self.visible_rect.clip(clip)
        if not visible:
            return pygame.Rect(0, 0, 0, 0)
        left = (visible.left - self.rect.left) // self.tile
        top = (visible.top - self.rect.top) // self.tile
        right = (visible.right - self.rect.left - 1) // self.tile + 1
        bottom = (visible.bottom - self.rect.top - 1) // self.tile + 1
        return pygame.Rect(left, top, right - left, bottom - top)

    def square_at(self, point: Coordinate) -> Coordinate | None:
        if self.visible_rect.collidepoint(point):
            x, y = point
            square = (x - self.rect.x) // self.tile, (y - self.rect.y) // self.tile
            if self.topology.contains(square):
                return square
        return None

    def bounds(self, square: Coordinate) -> pygame.Rect:
        x, y = square
        return pygame.Rect(self.rect.x + x * self.tile, self.rect.y + y * self.tile, self.tile, self.tile)


class BoardCamera:
    def __init__(self, area: pygame.Rect, topology: BoardTopology) -> None:
        self.area = area.copy()
        self.topology = topology
        self.fit()

    @property
    def geometry(self) -> BoardGeometry:
        return BoardGeometry(self.topology, self._rect.copy(), self._tile, self.area.copy())

    def configure(self, area: pygame.Rect, topology: BoardTopology) -> None:
        """Sync a layout change and keep the view when only wall terrain changes."""
        same_size = (topology.width, topology.height) == (self.topology.width, self.topology.height)
        self.topology = topology
        if same_size and self.area == area:
            return
        old_area = self.area
        self.area = area.copy()
        fitted = BoardGeometry.fit(topology, old_area)
        if not same_size or self._tile == fitted.tile:
            self.fit()
        else:
            self._rect.move_ip(area.centerx - old_area.centerx, area.centery - old_area.centery)
            if self._tile < BoardGeometry.fit(topology, area).tile:
                self.fit()
            else:
                self._rect.topleft = self._clamped_origin(self._rect)

    def fit(self) -> None:
        geometry = BoardGeometry.fit(self.topology, self.area)
        self._tile, self._rect = geometry.tile, geometry.rect

    def square_at(self, point: Coordinate) -> Coordinate | None:
        return self.geometry.square_at(point)

    def _clamped_origin(self, rect: pygame.Rect) -> Coordinate:
        area = self.area
        x = (max(area.right - rect.width, min(rect.x, area.left)) if rect.width > area.width
             else area.centerx - rect.width // 2)
        y = (max(area.bottom - rect.height, min(rect.y, area.top)) if rect.height > area.height
             else area.centery - rect.height // 2)
        return x, y

    def pan(self, delta: Coordinate) -> None:
        requested = self._rect.move(delta)
        x, y = self._clamped_origin(requested)
        # A wheel anchor can leave a margin. Let a drag close it without jumping.
        self._rect.x = min(max(requested.x, min(x, self._rect.x)), max(x, self._rect.x))
        self._rect.y = min(max(requested.y, min(y, self._rect.y)), max(y, self._rect.y))

    def zoom(self, point: Coordinate, steps: int) -> None:
        if steps == 0 or not self.area.collidepoint(point):
            return
        fitted = BoardGeometry.fit(self.topology, self.area).tile
        target = round(self._tile * 1.28 ** max(-8, min(steps, 8)))
        if steps > 0:
            target = max(self._tile + 1, target)
        tile = max(fitted, min(target, _MAX_ZOOM_TILE))
        if tile == self._tile:
            return
        if tile == fitted:
            self.fit()
            return
        self._zoom_at(point, tile)

    def _zoom_at(self, point: Coordinate, tile: int) -> None:
        x, y = point
        origin = (x - (x - self._rect.x) * tile // self._tile,
                  y - (y - self._rect.y) * tile // self._tile)
        anchored = self._rect.collidepoint(point)
        self._set_tile(tile, origin)
        if not anchored:
            self._rect.topleft = self._clamped_origin(self._rect)

    def _set_tile(self, tile: int, origin: Coordinate) -> None:
        self._tile = tile
        self._rect = pygame.Rect(*origin, tile * self.topology.width, tile * self.topology.height)

    def center(self) -> None:
        """Center the board at its current magnification."""
        self._rect.center = self.area.center

    def _center_on(self, square: Coordinate) -> None:
        x, y = self.geometry.bounds(square).center
        self._rect.move_ip(self.area.centerx - x, self.area.centery - y)
        self._rect.topleft = self._clamped_origin(self._rect)

    def show_last(self, square: Coordinate | None) -> None:
        """Bring a recent move into view at a readable scale."""
        if square is not None and self.topology.contains(square):
            if self._tile < MIN_INTERACTION_TILE:
                self._set_tile(MIN_INTERACTION_TILE, self._rect.topleft)
            self._center_on(square)

    def reveal(self, square: Coordinate) -> None:
        """Keep a keyboard focus visible using the smallest necessary pan."""
        if self.topology.contains(square):
            bounds = self.geometry.bounds(square)
            visible = bounds.clamp(self.area)
            self.pan((visible.x - bounds.x, visible.y - bounds.y))

    def activate_at(self, square: Coordinate) -> bool:
        """Return whether the input can act, or spend it zooming in."""
        if not self.topology.contains(square):
            return False
        if self._tile >= MIN_INTERACTION_TILE:
            return True
        visible = self.geometry.bounds(square).clip(self.area)
        if visible:
            self._zoom_at(visible.center, MIN_INTERACTION_TILE)
        else:
            self.show_last(square)
        return False

    def minimap_rect(self, area: pygame.Rect) -> pygame.Rect:
        if area.width <= 0 or area.height <= 0:
            return pygame.Rect(area.topleft, (0, 0))
        width, height = self.topology.width, self.topology.height
        scale = min(area.width / width, area.height / height)
        rect = pygame.Rect(0, 0, max(1, round(width * scale)), max(1, round(height * scale)))
        rect.center = area.center
        return rect

    def minimap_click(self, point: Coordinate, area: pygame.Rect) -> bool:
        """Center the selected minimap square without changing the zoom."""
        rect = self.minimap_rect(area)
        if not rect.collidepoint(point):
            return False
        x, y = point
        self._center_on(((x - rect.x) * self.topology.width // rect.width,
                         (y - rect.y) * self.topology.height // rect.height))
        return True
