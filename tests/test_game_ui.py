"""Drive the standard desktop controls through Pygame input events."""

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest.mock import patch

import pygame

from reversi_ex.ai.profiles import DifficultyId, EngineId
from reversi_ex.ai.runtime import SearchRuntime
from reversi_ex.application.game import GameSession, MatchPhase
from reversi_ex.application.match import AiConfigurationChanged
from reversi_ex.domain import Cell, Position, count_discs, legal_moves
from reversi_ex.presentation.game import GameUI, draw_game
from reversi_ex.presentation.widgets import CANVAS_SIZE, Viewport

BRIDGE = Path(__file__).resolve().parents[1] / "native/egaroucid_bridge/build/egaroucid-bridge-generic.exe"


class GameUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.dict(os.environ, {"SDL_VIDEODRIVER": "dummy"}):
            pygame.display.init()
        pygame.font.init()
        pygame.display.set_mode((8, 8))

    @classmethod
    def tearDownClass(cls):
        pygame.quit()

    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.runtime = SearchRuntime()
        self.addCleanup(self.close_runtime)
        self.game = GameUI(self.runtime, self.directory)
        self.canvas = pygame.Surface(CANVAS_SIZE)
        self.viewport = Viewport.fit(CANVAS_SIZE)
        self.now = 0

    def close_runtime(self):
        self.runtime.close()
        self.assertTrue(self.runtime.wait_closed(timeout=12))

    def draw(self):
        draw_game(self.canvas, self.game, (-1, -1), self.now)

    def click(self, key):
        self.draw()
        buttons = {button.key: button for button in self.game.skin.buttons}
        self.assertIn(key, buttons)
        self.click_at(buttons[key].rect.center)

    def click_at(self, point):
        self.game.handle(pygame.event.Event(pygame.MOUSEBUTTONUP, pos=point, button=1), self.viewport)

    def key(self, key):
        self.game.handle(pygame.event.Event(pygame.KEYDOWN, key=key, mod=0), self.viewport)

    def choose_profile(self, button, engine, difficulty):
        self.click(button)
        self.click(f"engine-{engine.value}")
        self.click(f"difficulty-{difficulty.value}")
        self.click("choose-profile")

    def wait_for(self, condition, timeout=12):
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            self.now += 15
            self.game.update(self.now)
            if condition():
                return
            sleep(0.015)
        self.fail(self.game.study_status if self.game.in_study else self.game.match_status)

    def test_two_players_history_pause_end_and_rematch(self):
        self.click("new")
        self.click("human-2")
        self.click("confirm-setup")
        initial = self.game.session.initial_position
        self.assertEqual(len(self.game.markers), 4)

        self.draw()
        self.click_at(self.game.geometry.bounds((0, 0)).center)
        self.assertIs(self.game.session.latest.position, initial)
        self.viewport = Viewport.fit((1024, 720))
        fit = self.viewport.rect
        x, y = self.game.geometry.bounds((3, 2)).center
        self.click_at((fit.x + x * fit.width // 1280, fit.y + y * fit.height // 800))
        self.viewport = Viewport.fit(CANVAS_SIZE)
        self.assertIsNotNone(self.game.animation)
        placed = self.game.session.latest.position
        self.assertEqual((count_discs(placed).black, count_discs(placed).white), (4, 1))
        self.assertEqual(placed.cell_at((3, 3)), Cell.BLACK)
        self.key(pygame.K_ESCAPE)
        self.assertTrue(self.game.paused)
        self.assertIsNone(self.game.animation)
        self.key(pygame.K_ESCAPE)

        self.click("history-0")
        self.assertEqual(self.game.display.position, initial)
        self.key(pygame.K_RETURN)
        self.assertEqual(self.game.session.latest.position, placed)
        self.click("save")
        self.game = GameUI(self.runtime, self.directory)
        self.click("load")
        self.assertFalse(self.game.session.at_latest)
        self.click("history-3")
        self.assertEqual(self.game.display.position, placed)

        self.key(pygame.K_DOWN)
        self.key(pygame.K_RETURN)
        self.assertGreater(self.game.session.latest.sequence, 1)
        self.key(pygame.K_SPACE)
        for _ in range(59):
            if self.game.session.phase is MatchPhase.FINISHED:
                break
            move = legal_moves(self.game.display.position)[0].coordinate
            self.click_at(self.game.geometry.bounds(move).center)
            self.key(pygame.K_SPACE)
        self.assertEqual(self.game.session.phase, MatchPhase.FINISHED)
        self.assertIsNone(self.game.session.reward)
        self.assertIsNotNone(self.game.display.result)
        match_id = self.game.session.match_id
        self.click("rematch")
        self.assertNotEqual(self.game.session.match_id, match_id)
        self.assertEqual(self.game.display.position, initial)

    def test_real_ex_reply_separate_analysis_and_study_save_roundtrip(self):
        self.draw()
        self.click_at(self.game.geometry.bounds((3, 2)).center)
        self.wait_for(lambda: self.game.session.latest.sequence >= 2)
        self.assertEqual(self.game.session.settings.white.profile.engine_id, EngineId.EX)
        self.key(pygame.K_SPACE)
        self.click("pause")
        self.click("analysis-visibility")
        self.choose_profile("analysis-profile", EngineId.EX, DifficultyId.EASY)
        self.assertTrue(self.game.analysis_pending)
        self.click("analyze")
        self.game.update(self.now)
        self.assertFalse(self.game.analysis_pending)
        self.assertIsNone(self.game.analysis_reply)
        self.click("analyze")
        self.wait_for(lambda: self.game.analysis_reply is not None)
        reply = self.game.analysis_reply
        self.assertIn(reply.status, {"complete", "partial"})
        self.assertEqual(reply.result.value_kind, "ex_points")
        self.assertEqual(self.game.session.settings.white.profile.difficulty_id, DifficultyId.NORMAL)
        self.assertEqual(self.game.analysis_config.profile.difficulty_id, DifficultyId.EASY)
        self.click("review")
        self.assertTrue(self.game.in_study)
        self.assertEqual(self.game.analysis_reply, reply)

        game_position = self.game.session.latest.position
        parent = self.game.study.selected_node
        self.click("candidate-0")
        self.assertEqual(self.game.study.selected_node, parent)
        self.assertNotEqual(self.game.display.position, parent.position)
        self.assertEqual(self.game.study.nodes, self.game.study.mainline)
        self.click("create-branch")
        branch = self.game.study.selected_node
        self.assertEqual(branch.parent_id, parent.node_id)
        self.assertEqual(self.game.session.latest.position, game_position)
        self.click("match-tab")
        self.click("review")
        self.assertIn(branch, self.game.study.nodes)
        self.click(f"branch-{branch.node_id}")
        self.click("save")

        self.game.show_match()
        self.game.session.end()
        self.game = GameUI(self.runtime, self.directory)
        self.click("study-tab")
        self.click("load")
        self.assertEqual(self.game.study.selected_node, branch)
        self.assertEqual(self.game.analysis_config.profile.difficulty_id, DifficultyId.EASY)
        self.click("mainline")
        self.assertEqual(self.game.study.selected_node, parent)
        self.click(f"branch-{branch.node_id}")
        self.assertEqual(self.game.study.selected_node, branch)

    def test_finish_and_load_a_rewarded_match_without_duplicate_exp(self):
        row = [Cell.EMPTY, Cell.WHITE, *([Cell.BLACK] * 6)]
        position = Position.from_rows([row, *([[Cell.BLACK] * 8] * 7)])
        self.game = GameUI(self.runtime, self.directory, session=GameSession.start(position))
        self.draw()
        self.click_at(self.game.geometry.bounds((0, 0)).center)
        self.assertIn("EXP +112", self.game.match_status)
        self.assertEqual(self.game.ledger.total, 112)
        self.click("save")
        self.click("history-0")
        self.click("history-3")
        self.game = GameUI(self.runtime, self.directory)
        self.click("load")
        self.assertEqual(self.game.session.phase, MatchPhase.FINISHED)
        self.assertEqual(self.game.ledger.total, 112)

    def test_unimplemented_native_profile_waits_for_an_explicit_change(self):
        self.click("new")
        self.click("ai-1")
        self.click("human-2")
        self.choose_profile("profile-1", EngineId.EGAROUCID, DifficultyId.MASTER)
        self.click("confirm-setup")
        self.wait_for(lambda: self.game.can_switch_failed_seat)
        self.assertEqual(self.game.session.ai_reply.status, "unsupported_search_mode")
        self.assertIn("Egaroucid", self.game.match_status)
        self.assertEqual(self.game.session.latest.sequence, 0)
        self.assertEqual(self.game.session.settings.black.profile.engine_id, EngineId.EGAROUCID)

        self.click("seat-use-ex")
        self.assertEqual(self.game.session.settings.black.profile.engine_id, EngineId.EX)
        self.assertEqual(self.game.session.settings.black.profile.difficulty_id, DifficultyId.MASTER)
        self.assertIsInstance(self.game.session.events[0], AiConfigurationChanged)

    @unittest.skipUnless(BRIDGE.is_file(), "requires the local Generic Egaroucid build")
    def test_real_native_lower_level_takes_the_black_turn(self):
        self.click("new")
        self.click("ai-1")
        self.click("human-2")
        self.choose_profile("profile-1", EngineId.EGAROUCID, DifficultyId.EASY)
        self.click("confirm-setup")
        self.wait_for(lambda: self.game.session.latest.sequence > 0)
        applied = self.game.session.latest.last_move
        self.assertEqual(applied.color, Cell.BLACK)
        self.assertIn(applied.move.coordinate, {move.coordinate for move in legal_moves(self.game.session.initial_position)})
        self.assertEqual(self.game.session.settings.black.profile.engine_id, EngineId.EGAROUCID)
        self.assertEqual(self.game.display.position.side_to_move, Cell.WHITE)
        self.key(pygame.K_SPACE)
        self.click("analysis-visibility")
        self.choose_profile("analysis-profile", EngineId.EX, DifficultyId.EASY)
        self.wait_for(lambda: self.game.analysis_reply is not None)
        self.assertEqual(self.game.analysis_reply.result.value_kind, "ex_points")
        self.choose_profile("analysis-profile", EngineId.EGAROUCID, DifficultyId.EASY)
        self.wait_for(lambda: self.game.analysis_reply is not None)
        self.assertEqual(self.game.analysis_reply.result.value_kind, "egaroucid_disc_difference")
        self.assertEqual(self.game.session.latest.last_move, applied)
