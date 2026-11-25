"""Shared camera input and Pygame drawing behavior on large boards."""

from hashlib import sha256
import os
import unittest
from unittest.mock import patch

import pygame

from reversi_ex.application.match import MoveApplied
from reversi_ex.domain import Cell, Mode, Position, apply_move, initial_position, legal_moves
from reversi_ex.editor import BoardDraft
from reversi_ex.presentation import board_view, palette
from reversi_ex.presentation.board_view import MoveAnimation, draw_board, draw_minimap, square_name
from reversi_ex.presentation.camera import MIN_INTERACTION_TILE, BoardCamera, BoardGeometry
from reversi_ex.presentation.editor_board import EditorBoard
from reversi_ex.presentation.widgets import Skin
from tests.pygame_support import init_dummy_display


def position_of(width, height, cell=Cell.EMPTY):
    return Position.from_rows([[cell] * width for _ in range(height)])


def full_overview(surface, geometry, position, cells, legal, last, focus, hover, anim, now):
    """Full row-major reference, including small cells whose markers can overlap."""
    board_view.draw_grid(surface, geometry, cells)
    squares = ((x, y) for y in range(cells.top, cells.bottom) for x in range(cells.left, cells.right))
    board_view._draw_pieces(surface, geometry, position, squares, legal, last, focus, hover, anim, now)


def full_minimap(position, size, colors):
    pixels = pygame.Surface((position.topology.width, position.topology.height))
    for index, stone in enumerate(position.stones):
        cell = Cell.WALL if position.topology.wall_mask[index] else Cell(stone)
        pixels.set_at(position.topology.coordinates(index), colors[cell])
    return pygame.transform.scale(pixels, size)


class BoardCameraTests(unittest.TestCase):
    def test_fit_projects_full_rectangles_into_the_viewport(self):
        area = pygame.Rect(47, 53, 576, 576)
        for width, height in ((64, 32), (64, 64), (29, 17)):
            with self.subTest(width=width, height=height):
                topology = position_of(width, height).topology
                geometry = BoardCamera(area, topology).geometry
                self.assertEqual(geometry.rect, BoardGeometry.fit(topology, area).rect)
                self.assertEqual(geometry.rect.center, area.center)
                self.assertEqual(geometry.visible_cells(area), pygame.Rect(0, 0, width, height))
                self.assertEqual(geometry.square_at(geometry.rect.topleft), (0, 0))
                self.assertEqual(geometry.square_at((geometry.rect.right - 1, geometry.rect.bottom - 1)),
                                 (width - 1, height - 1))
                self.assertIsNone(geometry.square_at(geometry.rect.bottomright))

    def test_wheel_zoom_preserves_the_square_under_the_cursor(self):
        area = pygame.Rect(35, 45, 575, 565)
        for width, height in ((64, 32), (64, 64), (29, 17)):
            camera = BoardCamera(area, position_of(width, height).topology)
            for square in ((0, 0), (26, 15), (width - 1, height - 1)):
                with self.subTest(width=width, height=height, square=square):
                    camera.fit()
                    point = camera.geometry.bounds(square).topleft
                    original = camera.geometry.tile
                    for _ in range(2):
                        camera.zoom(point, 1)
                        self.assertEqual(camera.square_at(point), square)
                    self.assertGreater(camera.geometry.tile, original)
                    camera.zoom(point, -1)
                    self.assertEqual(camera.square_at(point), square)
                    camera.zoom(point, -8)
                    self.assertEqual(camera.geometry.tile, original)
                    self.assertEqual(camera.square_at(point), square)

    def test_pan_clamps_edges_and_navigation_reveals_the_target(self):
        area = pygame.Rect(30, 35, 286, 200)
        camera = BoardCamera(area, position_of(64, 32).topology)
        camera.show_last((63, 31))
        zoomed = camera.geometry
        self.assertEqual(zoomed.tile, MIN_INTERACTION_TILE)
        self.assertEqual(zoomed.rect.bottomright, area.bottomright)
        self.assertEqual(camera.square_at((area.right - 1, area.bottom - 1)), (63, 31))
        self.assertIsNone(camera.square_at((area.left - 1, area.top)))
        camera.pan((5000, 5000))
        self.assertEqual(camera.geometry.rect.topleft, area.topleft)
        camera.center()
        self.assertEqual(camera.geometry.rect.center, area.center)
        self.assertEqual(camera.geometry.tile, zoomed.tile)
        camera.reveal((26, 1))
        self.assertTrue(area.contains(camera.geometry.bounds((26, 1))))
        revealed = camera.geometry.rect
        camera.show_last(None)
        self.assertEqual(camera.geometry.rect, revealed)

    def test_below_twenty_four_pixels_the_press_only_zooms(self):
        square = (26, 25)
        topology = position_of(64, 64).topology
        area = pygame.Rect(0, 0, 64 * 23, 64 * 23)
        camera = BoardCamera(area, topology)
        point = camera.geometry.bounds(square).center
        self.assertEqual(camera.geometry.tile, 23)
        self.assertFalse(camera.activate_at((-1, 25)))
        self.assertEqual(camera.geometry.tile, 23)
        self.assertFalse(camera.activate_at(square))
        self.assertEqual(camera.geometry.tile, 24)
        self.assertEqual(camera.square_at(point), square)
        self.assertTrue(camera.activate_at(square))

    def test_editor_topology_updates_keep_zoom_until_dimensions_change(self):
        draft = BoardDraft()
        draft.resize(64, 64)
        area = pygame.Rect(30, 90, 320, 280)
        board = EditorBoard(draft, area)
        square = (41, 38)
        self.assertFalse(board.edit_at(square))
        self.assertFalse(draft.painting)
        self.assertTrue(board.edit_at(square))
        zoomed = board.geometry
        draft.begin_stroke(square, Cell.WALL)
        draft.finish_stroke()
        self.assertIs(board.geometry.topology, draft.position.topology)
        self.assertEqual(board.geometry.rect, zoomed.rect)
        draft.resize(33, 17)
        self.assertEqual(board.geometry.rect, BoardGeometry.fit(draft.position.topology, area).rect)

    def test_above_z_coordinates(self):
        for square, expected in (((25, 0), "Z1"), ((26, 9), "AA10"), ((51, 29), "AZ30"),
                                 ((52, 30), "BA31"), ((63, 63), "BL64")):
            with self.subTest(square=square):
                self.assertEqual(square_name(square), expected)


class BoardDrawingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.environ.get("REVERSI_BOARD_NATIVE_VIDEO"):
            pygame.display.init()
        else:
            init_dummy_display()
        pygame.font.init()
        cls.screen = pygame.display.set_mode((640, 480))

    @classmethod
    def tearDownClass(cls):
        pygame.quit()

    def setUp(self):
        self.surface = pygame.Surface(self.screen.size)
        self.surface.fill(palette.BACKGROUND)
        self.skin = Skin()

    def present(self):
        self.screen.blit(self.surface, (0, 0))
        pygame.display.flip()
        pygame.event.pump()

    def test_river_minimap_displays_the_view_and_recent_move(self):
        position = initial_position(Mode.RIVER64)
        camera = BoardCamera(pygame.Rect(46, 60, 345, 290), position.topology)
        camera.show_last((63, 31))
        area = pygame.Rect(430, 90, 140, 140)
        last = (33, 16)
        minimap = draw_minimap(self.surface, camera, position, area, last=last)
        self.present()
        self.assertEqual(minimap.size, (140, 70))
        self.assertEqual(self.surface.get_at((minimap.x + 73, minimap.y + 36)), pygame.Color("#F0A885"))
        self.assertEqual(self.surface.get_at((minimap.right - 1, minimap.bottom - 4)), pygame.Color(palette.ACCENT))
        self.assertFalse(camera.minimap_click(area.topleft, area))
        self.assertTrue(camera.minimap_click((minimap.left + 1, minimap.top + 1), area))
        self.assertEqual(camera.geometry.tile, MIN_INTERACTION_TILE)
        self.assertEqual(camera.geometry.rect.topleft, camera.area.topleft)

    def test_panned_board_prunes_hidden_stones_and_clips_their_artwork(self):
        position = position_of(64, 64, Cell.BLACK)
        area = pygame.Rect(84, 75, 277, 218)
        camera = BoardCamera(area, position.topology)
        camera.show_last((44, 53))
        camera.pan((19, -13))
        geometry = camera.geometry
        initial_clip = pygame.Rect(0, 0, 320, 260)
        self.surface.set_clip(initial_clip)
        cells = geometry.visible_cells(initial_clip)
        outside = pygame.Rect(area.left - 5, area.top, 5, area.height)
        draw_board(self.surface, self.skin, geometry, position_of(64, 64))
        background = pygame.image.tobytes(self.surface.subsurface(outside), "RGB")
        last = cells.center
        x, y = last
        before = [[Cell.BLACK] * 64 for _ in range(64)]
        before[y][x] = Cell.EMPTY
        before[y][x + 1] = Cell.WHITE
        position, move = apply_move(Position.from_rows(before), last)
        animation = MoveAnimation(MoveApplied("camera-test", 1, Cell.BLACK, move), 0)
        with patch.object(board_view, "draw_board_stone", wraps=board_view.draw_board_stone) as stones:
            draw_board(self.surface, self.skin, geometry, position, last=last, animation=animation, now_ms=220)
        self.present()
        self.assertEqual(stones.call_count, cells.width * cells.height)
        self.assertLess(stones.call_count, len(position.stones))
        self.assertEqual(pygame.image.tobytes(self.surface.subsurface(outside), "RGB"), background)
        self.assertEqual(self.surface.get_clip(), initial_clip)

    def test_zoomed_labels_use_absolute_coordinates(self):
        position = initial_position(Mode.RIVER64)
        camera = BoardCamera(pygame.Rect(45, 59, 402, 240), position.topology)
        for square, expected_labels in (((26, 17), {"AA", "18"}), ((63, 31), {"BL", "32"})):
            with self.subTest(square=square):
                camera.show_last(square)
                with patch.object(board_view, "_axis_label", wraps=board_view._axis_label) as labels:
                    draw_board(self.surface, self.skin, camera.geometry, position, last=square)
                self.assertTrue(expected_labels.issubset({call.args[1] for call in labels.call_args_list}))
        self.present()

    def test_overview_draws_animated_stones_without_shaded_images(self):
        opening = initial_position(Mode.RIVER64)
        square = legal_moves(opening)[0].coordinate
        position, move = apply_move(opening, square)
        camera = BoardCamera(pygame.Rect(59, 62, 520, 300), position.topology)
        animation = MoveAnimation(MoveApplied("camera-test", 1, opening.side_to_move, move), 0)
        with patch.object(board_view, "stone_image", wraps=board_view.stone_image) as shaded:
            draw_board(self.surface, self.skin, camera.geometry, position, animation=animation, now_ms=220)
        self.present()
        shaded.assert_not_called()
        self.assertEqual(self.surface.get_at(camera.geometry.bounds(square).center), pygame.Color("#111923"))

    def test_cached_overview_matches_full_render_through_animation_and_view_changes(self):
        rows = [[Cell.BLACK if (x + y) % 4 else Cell.WHITE for x in range(64)] for y in range(64)]
        rows[30][30:33] = [Cell.EMPTY, Cell.WHITE, Cell.BLACK]
        rows[29][29] = Cell.WALL
        rows[31][29] = Cell.EMPTY
        initial = Position.from_rows(rows)
        moved, move = apply_move(initial, (30, 30))
        animation = MoveAnimation(MoveApplied("render", 1, Cell.BLACK, move), 0)
        camera = BoardCamera(pygame.Rect(35, 40, 540, 360), initial.topology)

        for zoom in (0, 2):
            camera.zoom(camera.geometry.rect.center, zoom)
            camera.pan((11, -7))
            for frame in (None, 0, 110, 200, 350):
                position = initial if frame is None else moved
                legal = frozenset({(30, 30), (29, 31)}) if frame is None else frozenset({(29, 31)})
                geometry = camera.geometry
                options = dict(last=None if frame is None else (30, 30), animation=None if frame is None else animation,
                               now_ms=frame or 0, legal=legal, focus=(30, 30),
                               pointer=geometry.bounds((29, 31) if frame == 200 else (30, 30)).center)
                expected = self.surface.copy()
                actual = self.surface.copy()
                for image in (expected, actual):
                    image.set_clip((40, 30, 470, 350))
                with patch.object(board_view, "_draw_overview", full_overview):
                    draw_board(expected, self.skin, geometry, position, **options)
                draw_board(actual, self.skin, geometry, position, **options)
                with self.subTest(tile=geometry.tile, frame=frame):
                    self.assertEqual(pygame.image.tobytes(actual, "RGB"), pygame.image.tobytes(expected, "RGB"))

    def test_layer_updates_walls_stones_masks_and_palette_on_clipped_and_tiny_tiles(self):
        rows = [[Cell((x % 5 + 2 * y) % 4) for x in range(64)] for y in range(64)]
        before = Position.from_rows(rows)
        for x, replacement in enumerate((Cell.WALL, Cell.WHITE, Cell.EMPTY, Cell.BLACK), 8):
            rows[7][x] = replacement
        after = Position.from_rows(rows)

        for tile in (1, 2, 3, 7, 13, 23):
            for step, position in enumerate((before, after, before)):
                geometry = BoardGeometry(position.topology, pygame.Rect(29, 32, tile * 64, tile * 64),
                                         tile, pygame.Rect(31, 37, 305, 203))
                legal = frozenset({(9, 7), (10 + step, 7), (12, 6)})
                last = (10, 7) if step else (11, 7)
                options = dict(last=last, legal=legal, focus=(9 + step, 7), pointer=geometry.bounds((10, 7)).center)
                expected, actual = self.surface.copy(), self.surface.copy()
                with patch.object(palette, "BOARD", "#273648" if step == 2 else palette.BOARD):
                    draw_board(actual, self.skin, geometry, position, **options)
                    with patch.object(board_view, "_draw_overview", full_overview):
                        draw_board(expected, self.skin, geometry, position, **options)
                with self.subTest(tile=tile, step=step):
                    self.assertEqual(sha256(pygame.image.tobytes(actual, "RGB")).digest(),
                                     sha256(pygame.image.tobytes(expected, "RGB")).digest())
                    size = (83 + step, 71)
                    colors = tuple(board_view.OVERVIEW_COLORS[cell] for cell in Cell)
                    self.assertEqual(pygame.image.tobytes(board_view.board_overview(position, size), "RGB"),
                                     pygame.image.tobytes(full_minimap(position, size, colors), "RGB"))

    def test_steady_dense_overview_reuses_pieces_and_updates_theme_and_markers(self):
        position = position_of(64, 64, Cell.BLACK)
        geometry = BoardGeometry.fit(position.topology, pygame.Rect(42, 41, 384, 384))
        square = (22, 25)
        draw_board(self.surface, self.skin, geometry, position, focus=square)
        with patch.object(board_view, "draw_board_stone", wraps=board_view.draw_board_stone) as stones:
            draw_board(self.surface, self.skin, geometry, position, focus=(32, 32))
            stones.assert_not_called()
        options = dict(last=square, pointer=(-1, -1))
        with patch.object(palette, "LAST_MOVE", "#FF00AA"):
            draw_board(self.surface, self.skin, geometry, position, **options)
            self.assertEqual(self.surface.get_at(geometry.bounds(square).center), pygame.Color("#FF00AA"))
        draw_board(self.surface, self.skin, geometry, position, **options)
        self.assertEqual(self.surface.get_at(geometry.bounds(square).center), pygame.Color(palette.LAST_MOVE))

    def test_legal_last_pointer_and_keyboard_have_distinct_marks(self):
        initial = initial_position(Mode.NORMAL)
        last = legal_moves(initial)[0].coordinate
        position, _ = apply_move(initial, last)
        legal = frozenset(move.coordinate for move in legal_moves(position))
        focus, hover = sorted(legal)[:2]
        geometry = BoardGeometry.fit(position.topology, pygame.Rect(52, 48, 384, 384))
        focus_bounds = geometry.bounds(focus)
        hover_bounds = geometry.bounds(hover)
        draw_board(self.surface, self.skin, geometry, position, legal=legal, last=last, focus=focus,
                   pointer=hover_bounds.center)
        self.present()
        self.assertEqual(self.surface.get_at(geometry.bounds(last).center), pygame.Color(palette.LAST_MOVE))
        self.assertEqual(self.surface.get_at(focus_bounds.center), pygame.Color(palette.LEGAL_MOVE))
        self.assertEqual(self.surface.get_at((focus_bounds.left + 4, focus_bounds.top + 4)), pygame.Color(palette.FOCUS))
        self.assertNotEqual(self.surface.get_at((focus_bounds.centerx, focus_bounds.top + 4)), pygame.Color(palette.FOCUS))
        self.assertEqual(self.surface.get_at((hover_bounds.centerx, hover_bounds.top + 2)), pygame.Color(palette.ACCENT))
