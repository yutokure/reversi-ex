"""Input and layout regressions when the window and drawable have different sizes."""

from hashlib import sha256
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
from unittest.mock import patch

import pygame

from reversi_ex.ai.runtime import SearchRuntime
from reversi_ex.application.configuration import AnalysisConfig, MatchSettings
from reversi_ex.application.game import GameSession
from reversi_ex.domain import BoardTopology, Position, apply_move, legal_moves, resolve_turn
from reversi_ex.presentation import board_view
from reversi_ex.presentation.editor_fields import position_text_input
from reversi_ex.presentation.game import GameUI, draw_game
from reversi_ex.presentation.widgets import Viewport
from reversi_ex.study import StudyDocument
from tests.pygame_support import init_dummy_display
from tests.test_board_view import full_minimap, full_overview


class ResponsiveUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_dummy_display()
        pygame.font.init()
        pygame.display.set_mode((8, 8))

    @classmethod
    def tearDownClass(cls):
        pygame.quit()

    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        runtime = SearchRuntime()
        self.addCleanup(runtime.wait_closed, 4)
        self.addCleanup(runtime.close)
        self.game = GameUI(runtime, directory, session=GameSession.start(settings=MatchSettings(white=None)))

    def resize(self, size, *, ratio=1):
        drawable = tuple(round(value * ratio) for value in size)
        self.viewport = Viewport.responsive(drawable, window_size=size)
        self.game.update_layout(self.viewport)
        self.canvas = pygame.Surface(self.viewport.canvas_size)
        self.draw()

    def draw(self):
        draw_game(self.canvas, self.game, (-1, -1), 0)
        self.controls = {button.key: button.rect for button in self.game.skin.buttons}

    def click(self, bounds):
        point = self.viewport.window_bounds(bounds).center
        for kind in (pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP):
            self.game.handle(pygame.event.Event(kind, pos=point, button=1), self.viewport)
        self.draw()

    def key(self, key):
        self.game.handle(pygame.event.Event(pygame.KEYDOWN, key=key, mod=0), self.viewport)
        self.draw()

    def test_square_size_preset_labels_fit_at_maximum_text_scale(self):
        self.game.skin.text_scale = 1.5
        self.resize((800, 500), ratio=2)
        self.click(self.controls["new"])
        for language in ("ja", "en"):
            with self.subTest(language=language):
                self.game.skin.language_id = language
                with patch.object(self.game.skin, "text", wraps=self.game.skin.text) as render:
                    self.draw()
                for size in (8, 12, 16):
                    control = self.controls[f"size-preset-{size}"]
                    labels = {call.args[1] for call in render.call_args_list if control.collidepoint(call.args[2])}
                    self.assertIn(str(size), labels)
                    self.click(control)
                    self.assertEqual((self.game.setup.width, self.game.setup.height), (size, size))

    def test_compact_details_preserve_board_camera_and_keyboard_move(self):
        self.game.skin.language_id = "en"
        self.game.skin.text_scale = 1.5
        self.resize((800, 500), ratio=2)
        self.assertFalse(self.game.info_open)
        before = self.game.geometry
        self.game.camera.zoom(before.rect.center, 1)
        before = self.game.geometry
        self.click(self.controls["show-info"])
        self.assertTrue(self.game.workspace.panel_page)
        self.assertNotIn("board-fit", self.controls)
        self.assertIn("match-tools", self.controls)
        self.key(self.game.key_for("legal_move"))
        self.key(pygame.K_RETURN)
        self.assertEqual(self.game.session.latest.sequence, 0)
        self.assertNotEqual(self.game.skin.focus, "board")

        self.game.skin.focus = "show-info"
        self.key(pygame.K_RETURN)
        self.assertFalse(self.game.info_open)
        self.assertEqual(self.game.geometry, before)
        self.key(self.game.key_for("legal_move"))
        self.key(pygame.K_RETURN)
        self.assertEqual(self.game.session.latest.sequence, 1)

    def test_compact_study_analyzes_selects_and_steps_pv_with_board_visible(self):
        self.resize((800, 500), ratio=2)
        self.click(self.controls["study-tab"])
        self.assertTrue(self.game.in_study)
        self.game.skin.text_scale = 1.5
        self.draw()
        self.click(self.controls["research-compact-help"])
        self.assertIn("help-topic-research", self.controls)
        self.assertNotIn("research-compact-search", self.controls)
        self.key(pygame.K_ESCAPE)
        self.assertIn("research-compact-search", self.controls)
        self.game.study.set_analysis_config(AnalysisConfig.choose("ex", "normal"))
        self.draw()
        self.click(self.controls["research-compact-search"])
        deadline = monotonic() + 5
        while self.game.research.analysis.current_pending and monotonic() < deadline:
            self.game.research.update()
            sleep(.01)
        self.draw()
        result, candidates = self.game.research._candidate_data()
        self.assertIsNotNone(result)
        self.assertGreaterEqual(len(candidates), 2)
        candidate = candidates[1]
        selected = f"research-compact-{candidate.move}"
        original = self.game.study.selected_node.position
        for language in ("ja", "en"):
            self.game.skin.language_id = language
            self.draw()
            self.assertGreaterEqual(self.viewport.window_bounds(self.controls[selected]).height, 25)
            self.click(self.controls[selected])
            self.assertEqual(self.game.study.preview_progress[0], 1)
            self.assertEqual(self.game.display.last, candidate.move)
            self.assertFalse(self.game.info_open)
            self.game.skin.focus = "research-compact-back"
            self.key(pygame.K_RETURN)
            self.assertEqual(self.game.display.position, original)
            self.assertEqual(self.game.skin.focus, "research-compact-next")
            self.key(pygame.K_RETURN)
            self.assertEqual(self.game.display.last, candidate.move)
            before = self.game.geometry
            self.click(self.controls["show-info"])
            self.click(self.controls["show-info"])
            self.assertEqual(self.game.geometry, before)
            self.assertEqual(self.game.display.last, candidate.move)

    def test_dense_study_pv_and_camera_changes_match_uncached_scene_pixels(self):
        rng = Random(9021)
        walls = bytes(rng.random() < .03 for _ in range(4096))
        position = Position(BoardTopology(64, 64, walls),
                            bytes(0 if wall else rng.choice((0, 1, 1, 2, 2)) for wall in walls))
        study = StudyDocument(position, analysis_config=AnalysisConfig.choose("ex", "normal"))
        self.game._open_study(study)
        self.game.skin.text_scale = 1.5
        self.game._info_open = False
        moves = sorted((m.coordinate for m in legal_moves(position)), key=lambda p: abs(p[0] - 32) + abs(p[1] - 32))
        after, _ = apply_move(position, moves[0])
        line = moves[0], legal_moves(resolve_turn(after).position)[0].coordinate

        def check_render():
            draw_game(self.canvas, self.game, self.game.geometry.rect.center, 25)
            expected = pygame.Surface(self.canvas.size)
            with patch.object(board_view, "_draw_overview", full_overview), patch.object(
                board_view, "_overview_pixels", full_minimap,
            ):
                draw_game(expected, self.game, self.game.geometry.rect.center, 25)
            self.assertEqual(sha256(pygame.image.tobytes(self.canvas, "RGB")).digest(),
                             sha256(pygame.image.tobytes(expected, "RGB")).digest())

        for size, language in (((800, 500), "ja"), ((1280, 800), "en"), ((3840, 2160), "ja")):
            with self.subTest(size=size, language=language):
                self.game.skin.language_id = language
                self.resize(size)
                self.game.camera.fit()
                check_render()
                while self.game.geometry.tile < 18:
                    self.game.camera.zoom(self.game.geometry.visible_rect.center, 1)
                check_render()
                self.game.camera.pan((19, -7))
                check_render()
                self.game.camera.pan((1, 0))
                with patch.object(self.game.research, "candidate_markers",
                                  return_value=tuple((coord, rank) for rank, coord in enumerate(moves[:3], 1))):
                    check_render()
                self.game.research._load_pv(line)
                check_render()
                self.game.research._step_pv(line, True)
                check_render()
                self.game.research.clear_preview()
                check_render()

    def test_wide_layout_expands_board_and_uses_real_dpi_for_controls_and_ime(self):
        self.resize((1280, 800))
        original = self.game.workspace
        self.resize((1600, 900), ratio=1.5)
        self.assertEqual(self.viewport.canvas_size, (1600, 900))
        self.assertEqual(self.viewport.rect.size, (2400, 1350))
        self.assertTrue(self.game.info_open)
        self.assertGreater(self.game.workspace.board.width, original.board.width)
        self.assertGreater(self.game.workspace.info.width, original.info.width)
        self.assertTrue(all(self.canvas.get_rect().contains(bounds) for bounds in self.controls.values()))

        move = legal_moves(self.game.display.position)[0].coordinate
        self.click(self.game.geometry.bounds(move))
        self.assertEqual(self.game.session.latest.last_move.move.coordinate, move)

        self.click(self.controls["editor-tab"])
        self.click(self.controls["save"])
        field = self.controls["dialog-field-0"]
        expected = self.viewport.window_bounds(field)
        with patch("pygame.key.set_text_input_rect") as set_input_rect:
            position_text_input(field, self.viewport)
        set_input_rect.assert_called_once_with(expected)
        point = self.viewport.logical(expected.center)
        self.assertTrue(field.collidepoint(point))

    def test_exact_4k_replication_across_os_display_scales(self):
        for points in ((3840, 2160), (1920, 1080)):
            with self.subTest(points=points):
                viewport = Viewport.responsive((3840, 2160), window_size=points)
                self.assertEqual(viewport.canvas_size, (1920, 1080))
                self.assertEqual(viewport.window_rect.size, points)
                self.assertTrue(viewport.integer_upscale)
        self.assertFalse(Viewport.responsive((2560, 1440)).integer_upscale)
