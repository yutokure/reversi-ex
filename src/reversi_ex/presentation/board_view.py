"""Draw a shared-domain board and project screen input to its coordinates."""

from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache
from math import cos, pi

import pygame

from reversi_ex.application.match import MoveApplied
from reversi_ex.domain import BoardTopology, Cell, Color, Coordinate, Position, opponent

from . import palette
from .camera import MIN_INTERACTION_TILE, BoardCamera, BoardGeometry
from .widgets import Skin

OVERVIEW_COLORS = {Cell.EMPTY: palette.BOARD, Cell.BLACK: "#111923", Cell.WHITE: "#F3F2E9", Cell.WALL: "#657284"}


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
    cells = geometry.visible_cells(image.get_clip())
    draw_grid(image, geometry, cells)
    for y in range(cells.top, cells.bottom):
        for x in range(cells.left, cells.right):
            bounds = geometry.bounds((x, y))
            cell = position.cell_at((x, y))
            if cell is Cell.WALL:
                pygame.draw.rect(image, palette.PANEL, bounds)
            elif cell is not Cell.EMPTY:
                color = palette.LIGHT_STONE if cell is Cell.WHITE else "#151A20"
                pygame.draw.circle(image, color, bounds.center, max(1, geometry.tile // 3))
    return image


def board_overview(position: Position, size: tuple[int, int]) -> pygame.Surface:
    """Render the cells as pixels before scaling to a thumbnail or minimap."""
    return _overview_pixels(position, size, tuple(OVERVIEW_COLORS[cell] for cell in Cell))


@lru_cache(maxsize=64)
def _overview_pixels(position: Position, size: tuple[int, int], colors: tuple[str, ...]) -> pygame.Surface:
    topology = position.topology
    indices = position.stones
    if 1 in topology.wall_mask:
        wall_index = int(Cell.WALL)
        indices = bytes(wall_index if wall else stone for wall, stone in zip(topology.wall_mask, indices))
    pixels = pygame.image.frombytes(indices, (topology.width, topology.height), "P")
    pixels.set_palette(tuple(pygame.Color(color) for color in colors))
    return pygame.transform.scale(pixels, size)


def draw_minimap(
    surface: pygame.Surface, camera: BoardCamera, position: Position, area: pygame.Rect, *,
    last: Coordinate | None = None,
) -> pygame.Rect:
    """Draw the whole position with the camera's visible extent and recent move."""
    minimap = camera.minimap_rect(area)
    if not minimap:
        return minimap
    surface.blit(board_overview(position, minimap.size), minimap)
    geometry = camera.geometry
    rect, visible = geometry.rect, geometry.visible_rect
    if visible:
        left = (visible.left - rect.left) * minimap.width // rect.width
        top = (visible.top - rect.top) * minimap.height // rect.height
        right = ((visible.right - rect.left) * minimap.width + rect.width - 1) // rect.width
        bottom = ((visible.bottom - rect.top) * minimap.height + rect.height - 1) // rect.height
        outline = pygame.Rect(minimap.x + left, minimap.y + top, right - left, bottom - top)
        pygame.draw.rect(surface, palette.ACCENT, outline, width=1)
    if last is not None and position.topology.contains(last):
        x, y = last
        marker = (
            minimap.x + (2 * x + 1) * minimap.width // (2 * position.topology.width),
            minimap.y + (2 * y + 1) * minimap.height // (2 * position.topology.height),
        )
        clip = surface.get_clip()
        surface.set_clip(clip.clip(minimap))
        try:
            pygame.draw.circle(surface, palette.LAST_MOVE, marker, 3)
        finally:
            surface.set_clip(clip)
    return minimap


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


def draw_board_stone(
    surface: pygame.Surface, color: Color, tile: int, radius: int, center: Coordinate, *, compression: float = 1,
) -> None:
    if tile >= MIN_INTERACTION_TILE:
        draw_stone(surface, color, radius, center, compression=compression)
    else:
        flat = pygame.Rect(0, 0, min(tile, 2 * radius), min(tile, max(1, round(2 * radius * compression))))
        flat.center = center
        pygame.draw.ellipse(surface, OVERVIEW_COLORS[color], flat)


@lru_cache(maxsize=24)
def _wall_image(tile: int, color: str) -> pygame.Surface:
    image = pygame.Surface((tile, tile), pygame.SRCALPHA)
    inset = min(2, tile // 5)
    pygame.draw.rect(image, color, image.get_rect().inflate(-2 * inset, -2 * inset), border_radius=inset * 2)
    return image


def draw_wall(surface: pygame.Surface, bounds: pygame.Rect, color: str) -> None:
    surface.blit(_wall_image(bounds.width, color), bounds)


def draw_square_cursor(surface: pygame.Surface, bounds: pygame.Rect, *,
                       focused: bool = False, hovered: bool = False) -> None:
    """Outline the pointer square and use corner brackets for keyboard focus."""
    tile = bounds.width
    if hovered:
        inset = min(2, tile // 4)
        pygame.draw.rect(surface, palette.ACCENT, bounds.inflate(-2 * inset, -2 * inset),
                         width=1, border_radius=min(4, tile // 5))
    if focused:
        inset = min(4, tile // 5)
        frame = bounds.inflate(-2 * inset, -2 * inset)
        if tile <= 4:
            pygame.draw.rect(surface, palette.FOCUS, frame, width=1)
            return
        length = max(1, min(frame.width // 2 - 1, tile // 4))
        width = 2 if tile >= MIN_INTERACTION_TILE else 1
        for x, dx in ((frame.left, 1), (frame.right - 1, -1)):
            for y, dy in ((frame.top, 1), (frame.bottom - 1, -1)):
                pygame.draw.lines(surface, palette.FOCUS, False,
                                  ((x, y + dy * length), (x, y), (x + dx * length, y)), width)


def _draw_last_marker(surface: pygame.Surface, bounds: pygame.Rect) -> None:
    x, y = bounds.center
    if bounds.width < 5:
        pygame.draw.rect(surface, palette.LAST_MOVE, (x, y, 1, 1))
        return
    radius = max(1, min(9, bounds.width // 7))
    for size, color in ((radius + 1, palette.BACKGROUND), (radius, palette.LAST_MOVE)):
        pygame.draw.polygon(surface, color, ((x, y - size), (x + size, y), (x, y + size), (x - size, y)))


@lru_cache(maxsize=8)
def _grid_image(width: int, height: int, tile: int, parity: int, board: str, line: str) -> pygame.Surface:
    grid = pygame.Surface((width * tile, height * tile))
    grid.fill(board)
    for row in range(height):
        for column in range(width):
            if (row + column + parity) % 2:
                pygame.draw.rect(grid, "#143F47", (column * tile, row * tile, tile, tile))
    if tile > 1:
        for column in range(width):
            x = column * tile
            pygame.draw.line(grid, line, (x, 0), (x, grid.height))
        for row in range(height):
            y = row * tile
            pygame.draw.line(grid, line, (0, y), (grid.width, y))
    return grid


def draw_grid(surface: pygame.Surface, geometry: BoardGeometry, cells: pygame.Rect, *, stars: bool = True) -> None:
    if not cells:
        return
    tile = geometry.tile
    origin = geometry.bounds(cells.topleft).topleft
    surface.blit(_grid_image(cells.width, cells.height, tile, (cells.x + cells.y) % 2,
                             palette.BOARD, palette.BOARD_LINE), origin)
    if stars and tile >= MIN_INTERACTION_TILE and (geometry.topology.width, geometry.topology.height) == (8, 8):
        for column, row in ((2, 2), (6, 2), (2, 6), (6, 6)):
            pygame.draw.circle(surface, palette.BOARD_EDGE, geometry.bounds((column, row)).topleft, 3)


@lru_cache(maxsize=256)
def _axis_label(font: pygame.font.Font, label: str, color: str) -> pygame.Surface:
    return font.render(label, True, color)


def _draw_coordinates(surface: pygame.Surface, skin: Skin, geometry: BoardGeometry, visible: pygame.Rect) -> None:
    cells = geometry.visible_cells(visible)
    tile = geometry.tile
    font = skin.font(13 if tile < 30 else 15, False)
    columns = (max(font.size("AW")[0], font.size("BW")[0]) + 1 + tile - 1) // tile
    rows = (font.get_height() + tile - 1) // tile
    for column in range(cells.left, cells.right):
        center = geometry.bounds((column, 0)).centerx
        if column % columns == 0 and visible.left <= center < visible.right:
            label = _axis_label(font, column_name(column), palette.TEXT_MUTED)
            surface.blit(label, label.get_rect(center=(center, visible.y - 15)))
    for row in range(cells.top, cells.bottom):
        center = geometry.bounds((0, row)).centery
        if row % rows == 0 and visible.top <= center < visible.bottom:
            label = _axis_label(font, str(row + 1), palette.TEXT_MUTED)
            surface.blit(label, label.get_rect(center=(visible.x - 17, center)))


def draw_board(
    surface: pygame.Surface, skin: Skin, geometry: BoardGeometry, position: Position, *,
    legal: frozenset[Coordinate] = frozenset(), last: Coordinate | None = None, focus: Coordinate | None = None,
    animation: MoveAnimation | None = None, now_ms: int = 0, pointer: Coordinate | None = None,
) -> None:
    visible = geometry.visible_rect
    if not visible:
        return
    frame = visible.inflate(66, 58)
    pygame.draw.rect(surface, "#132337", frame, border_radius=14)
    pygame.draw.rect(surface, palette.SEPARATOR, frame, width=1, border_radius=14)
    pygame.draw.rect(surface, "#0B1422", visible.inflate(10, 10), border_radius=4)
    _draw_coordinates(surface, skin, geometry, visible)
    old_clip = surface.get_clip()
    clip = visible.clip(old_clip)
    cells = geometry.visible_cells(clip)
    if not cells:
        return
    surface.set_clip(clip)
    try:
        hover = geometry.square_at(skin.pointer if pointer is None else pointer)
        if geometry.tile < MIN_INTERACTION_TILE:
            _draw_overview(surface, geometry, position, cells, legal, last, focus, hover, animation, now_ms)
        else:
            draw_grid(surface, geometry, cells)
            squares = ((x, y) for y in range(cells.top, cells.bottom) for x in range(cells.left, cells.right))
            _draw_pieces(surface, geometry, position, squares, legal, last, focus, hover, animation, now_ms)
        pygame.draw.rect(surface, palette.BOARD_EDGE, visible, width=1)
    finally:
        surface.set_clip(old_clip)


@dataclass(slots=True)
class _OverviewLayer:
    image: pygame.Surface
    position: Position | None = None
    legal: frozenset[Coordinate] = frozenset()
    last: Coordinate | None = None
    moving: frozenset[Coordinate] = frozenset()
    tiny_cursors: tuple[Coordinate | None, Coordinate | None] = (None, None)


@lru_cache(maxsize=3)
def _retained_overview(
    width: int, height: int, tile: int, region: tuple[int, int, int, int], colors: tuple[str, ...],
) -> _OverviewLayer:
    """One mutable board image per visible region, shared only by the UI thread."""
    return _OverviewLayer(pygame.Surface((region[2] * tile, region[3] * tile)))


@lru_cache(maxsize=12)
def _overview_tiles(tile: int, colors: tuple[str, ...]) -> tuple[tuple[pygame.Surface, ...], ...]:
    """Opaque grid cells share the same stone, wall and legal-dot artwork as the full renderer."""
    rows = []
    bounds = pygame.Rect(0, 0, tile, tile)
    radius = max(1, round(tile * .38))
    for parity in (0, 1):
        empty = _grid_image(1, 1, tile, parity, palette.BOARD, palette.BOARD_LINE)
        black, white, wall, dot = (empty.copy() for _ in range(4))
        draw_board_stone(black, Cell.BLACK, tile, radius, bounds.center)
        draw_board_stone(white, Cell.WHITE, tile, radius, bounds.center)
        draw_wall(wall, bounds, palette.PANEL)
        pygame.draw.circle(dot, palette.LEGAL_MOVE, bounds.center, max(1, min(5, tile // 6)))
        rows.append((empty, black, white, wall, dot))
    return tuple(rows)


def _cell_blits(position, squares, cells, tile, tiles, legal, moving):
    """Stream stamps to SDL so a cold 4096-cell view needs no list of blit commands."""
    topology = position.topology
    dot = len(Cell)
    for square in squares:
        x, y = square
        index = y * topology.width + x
        kind = Cell.WALL if topology.wall_mask[index] else position.stones[index]
        if square in moving:
            kind = Cell.EMPTY
        elif not kind and square in legal:
            kind = dot
        yield tiles[(x + y) % 2][kind], ((x - cells.left) * tile, (y - cells.top) * tile)


def _changed_cells(old: bytes, new: bytes, stride: int, region: pygame.Rect) -> set[Coordinate]:
    changed = set()
    if old is new:
        return changed
    for y in range(region.top, region.bottom):
        start = y * stride + region.left
        before, after = old[start:start + region.width], new[start:start + region.width]
        if before != after:
            changed.update((x, y) for x, (a, b) in enumerate(zip(before, after), region.left) if a != b)
    return changed


def _overview_layer(
    position: Position, tile: int, region: tuple[int, int, int, int], legal: frozenset[Coordinate],
    last: Coordinate | None, moving: frozenset[Coordinate], colors: tuple[str, ...],
    tiny_cursors: tuple[Coordinate | None, Coordinate | None],
) -> pygame.Surface:
    topology = position.topology
    layer = _retained_overview(topology.width, topology.height, tile, region, colors)
    previous = layer.position
    if (previous is position and layer.legal == legal and layer.last == last and layer.moving == moving
            and layer.tiny_cursors == tiny_cursors):
        return layer.image
    cells = pygame.Rect(region)
    board = pygame.Rect(-cells.x * tile, -cells.y * tile, topology.width * tile, topology.height * tile)
    geometry = BoardGeometry(topology, board, tile)
    dirty = None
    # At 1px even a legal dot can spill into a neighbour. Preserve the original paint order there.
    if previous is not None and tile >= 3:
        dirty = _changed_cells(previous.stones, position.stones, topology.width, cells)
        dirty.update(_changed_cells(previous.topology.wall_mask, topology.wall_mask, topology.width, cells))
        dirty.update(layer.legal ^ legal)
        dirty.update(layer.moving ^ moving)
        if layer.last != last:
            dirty.update(p for p in (layer.last, last) if p is not None)
        dirty = {p for p in dirty if cells.collidepoint(p)}
        if len(dirty) > cells.width * cells.height // 2:
            dirty = None
    squares = (dirty if dirty is not None else
               ((x, y) for y in range(cells.top, cells.bottom) for x in range(cells.left, cells.right)))
    layer.position = None
    if tile < 3:
        draw_grid(layer.image, geometry, cells)
        _draw_pieces(layer.image, geometry, position, (s for s in squares if s not in moving),
                     legal, last, *tiny_cursors, None, 0)
    else:
        tiles = _overview_tiles(tile, colors)
        layer.image.fblits(_cell_blits(position, squares, cells, tile, tiles, legal, moving))
        if last is not None and last not in moving and cells.collidepoint(last):
            _draw_last_marker(layer.image, geometry.bounds(last))
    layer.position, layer.legal, layer.last, layer.moving = position, legal, last, moving
    layer.tiny_cursors = tiny_cursors
    return layer.image


def _draw_overview(surface, geometry, position, cells, legal, last, focus, hover, animation, now_ms):
    if geometry.tile < 3 and animation:
        draw_grid(surface, geometry, cells)
        squares = ((x, y) for y in range(cells.top, cells.bottom) for x in range(cells.left, cells.right))
        _draw_pieces(surface, geometry, position, squares, legal, last, focus, hover, animation, now_ms)
        return
    moving = frozenset()
    if animation:
        move = animation.event.move
        moving = frozenset((*map(position.topology.coordinates, move.flipped_indices), move.coordinate))
    colors = (palette.BOARD, palette.BOARD_LINE, palette.PANEL, palette.LEGAL_MOVE, palette.LAST_MOVE,
              palette.BACKGROUND, OVERVIEW_COLORS[Cell.BLACK], OVERVIEW_COLORS[Cell.WHITE])
    tiny_cursors = (focus, hover if hover in legal else None) if geometry.tile < 3 else (None, None)
    image = _overview_layer(position, geometry.tile, tuple(cells), legal, last, moving, colors, tiny_cursors)
    surface.blit(image, geometry.bounds(cells.topleft))
    if geometry.tile < 3:
        return
    # Draw changed squares in the same row-major order as the full renderer.
    overlays = set(moving)
    if focus is not None:
        overlays.add(focus)
    if hover in legal:
        overlays.add(hover)
    squares = (p for p in sorted(overlays, key=lambda p: (p[1], p[0])) if cells.collidepoint(p))
    _draw_pieces(surface, geometry, position, squares, legal, last, focus, hover, animation, now_ms,
                 cursor_only=overlays - moving)


def _draw_pieces(
    surface: pygame.Surface, geometry: BoardGeometry, position: Position, squares: Iterable[Coordinate],
    legal: frozenset[Coordinate], last: Coordinate | None, focus: Coordinate | None, hover: Coordinate | None,
    animation: MoveAnimation | None, now_ms: int, *, cursor_only: set[Coordinate] | None = None,
) -> None:
    tile = geometry.tile
    flipped = frozenset(animation.event.move.flipped_indices) if animation else frozenset()
    elapsed = now_ms - animation.opened_ms if animation else 0
    radius = max(1, round(tile * 0.38))
    for square in squares:
        if cursor_only and square in cursor_only:
            draw_square_cursor(surface, geometry.bounds(square), focused=square == focus,
                               hovered=square == hover and square in legal)
            continue
        bounds = geometry.bounds(square)
        center = bounds.center
        index = square[1] * geometry.topology.width + square[0]
        cell = Cell.WALL if position.topology.wall_mask[index] else Cell(position.stones[index])
        if cell is Cell.WALL:
            draw_wall(surface, bounds, palette.PANEL)
        elif cell is not Cell.EMPTY:
            stone_radius, compression = radius, 1.0
            if animation and index in flipped:
                flip_elapsed = elapsed - animation.placement_ms - animation.delay(square)
                progress = (max(0.0, min(1.0, flip_elapsed / animation.flip_ms))
                            if animation.flip_ms else float(flip_elapsed >= 0))
                cell = opponent(cell) if progress < 0.5 else cell
                compression = max(0.08, abs(cos(pi * progress)))
            if animation and square == animation.event.move.coordinate and elapsed < animation.placement_ms:
                progress = max(0.0, elapsed / animation.placement_ms)
                center = center[0], center[1] - round(min(8, tile // 6) * (1 - progress))
                stone_radius = max(1, round(radius * (1.12 - 0.12 * progress)))
            draw_board_stone(surface, cell, tile, stone_radius, center, compression=compression)
        elif square in legal:
            pygame.draw.circle(surface, palette.LEGAL_MOVE,
                               center, max(1, min(5, tile // 6)))
        if square == last:
            _draw_last_marker(surface, bounds)
        hovered = square == hover and square in legal
        if square == focus or hovered:
            draw_square_cursor(surface, bounds, focused=square == focus, hovered=hovered)
