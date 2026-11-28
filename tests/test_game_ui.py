"""Drive the standard desktop controls through Pygame input events."""

import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest.mock import PropertyMock, patch

import pygame

from reversi_ex.ai.profiles import EX_NATIVE_VERSION, DifficultyId, EngineId
from reversi_ex.ai.result import EngineResult, ExCandidate
from reversi_ex.ai.runtime import SearchReply, SearchRuntime
from reversi_ex.application.configuration import AiSeatConfig, AnalysisConfig, MatchSettings
from reversi_ex.application.dungeon import DungeonReply, DungeonRuntime
from reversi_ex.application.game import DungeonSource, GameSession, MatchPhase
from reversi_ex.application.match import AiConfigurationChanged
from reversi_ex.domain import Cell, Mode, Position, Victory, count_discs, legal_moves
from reversi_ex.generation import DungeonAttempt, DungeonFailureReason, DungeonProvenance
from reversi_ex.storage.legacy_board import parse_legacy_board
from reversi_ex.storage.match_records import load_match, match_record_path, save_match
from reversi_ex.storage.study_records import StudyLibrary
from reversi_ex.storage.view_preferences import MotionMode
from reversi_ex.study import StudyDocument
from reversi_ex.presentation.game import GameUI, draw_game
from reversi_ex.presentation.widgets import CANVAS_SIZE, Viewport
from tests.pygame_support import init_dummy_display

BRIDGE = Path(__file__).resolve().parents[1] / "native/egaroucid_bridge/build/egaroucid-bridge-generic.exe"


class GameUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_dummy_display()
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
        skin = self.game.skin
        if self.game.in_editor and self.game.settings is None:
            skin = self.game.editor.skin
        buttons = {button.key: button for button in skin.buttons}
        if key not in buttons and key in {
            "edit-position", "copy-position", "export-position", "restore-draft", "regenerate", "dungeon-match-details",
        } and "match-tools" in buttons:
            self.click_at(buttons["match-tools"].rect.center)
            self.draw()
            buttons = {button.key: button for button in skin.buttons}
        self.assertIn(key, buttons)
        self.click_at(buttons[key].rect.center)

    def click_at(self, point):
        if self.game.in_editor and self.game.settings is None:
            self.game.handle(pygame.event.Event(pygame.MOUSEBUTTONDOWN, pos=point, button=1), self.viewport)
        self.game.handle(pygame.event.Event(pygame.MOUSEBUTTONUP, pos=point, button=1), self.viewport)

    def key(self, key, mod=0):
        self.game.handle(pygame.event.Event(pygame.KEYDOWN, key=key, mod=mod), self.viewport)

    def edit_study_field(self, field, text):
        self.click(f"research-library-{field}")
        self.key(pygame.K_a, pygame.KMOD_CTRL)
        self.game.handle(pygame.event.Event(pygame.TEXTINPUT, text=text), self.viewport)
        self.key(pygame.K_RETURN)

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
        self.fail(self.game.notice or (self.game.study_status if self.game.in_study else self.game.match_status))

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

    def test_large_board_camera_consumes_first_click_and_preserves_match_across_study(self):
        cells = [[Cell.EMPTY] * 64 for _ in range(64)]
        cells[31][31], cells[31][32] = Cell.WHITE, Cell.BLACK
        cells[32][31], cells[32][32] = Cell.BLACK, Cell.WHITE
        initial = Position.from_rows(cells)
        session = GameSession.start(initial, settings=MatchSettings(white=None), mode=Mode.SANDBOX)
        self.game = GameUI(self.runtime, self.directory, session=session)
        self.viewport = Viewport.fit((2100, 1440), window_size=(1050, 720))
        self.game.update_layout(self.viewport)
        self.assertFalse(self.game.info_open)

        def window_point(point):
            x, y = point
            view = self.viewport.window_rect
            return view.x + x * view.width // 1280, view.y + y * view.height // 800

        self.game.toggle_info()
        self.assertTrue(self.game.info_open)
        self.game.toggle_info()
        square = legal_moves(initial)[0].coordinate
        original_tile = self.game.geometry.tile
        self.draw()
        self.click_at(window_point(self.game.geometry.bounds(square).center))
        self.assertEqual(session.latest.sequence, 0)
        self.assertGreater(self.game.geometry.tile, original_tile)
        center = self.game.geometry.bounds(square).center
        at = window_point(center)
        self.game.handle(pygame.event.Event(pygame.MOUSEWHEEL, pos=at, y=1), self.viewport)
        old_rect = self.game.geometry.rect
        self.game.handle(pygame.event.Event(pygame.MOUSEBUTTONDOWN, pos=at, button=2), self.viewport)
        dragged = window_point((center[0] + 60, center[1]))
        self.game.handle(pygame.event.Event(pygame.MOUSEMOTION, pos=dragged), self.viewport)
        self.game.handle(pygame.event.Event(pygame.MOUSEBUTTONUP, pos=dragged, button=2), self.viewport)
        self.assertNotEqual(self.game.geometry.rect, old_rect)
        self.assertEqual(session.latest.sequence, 0)
        self.key(pygame.K_l)
        focus = self.game.board_focus
        self.assertIn(focus, self.game.markers)
        self.key(pygame.K_RETURN)
        self.assertEqual(session.latest.last_move.move.coordinate, focus)
        match_geometry = self.game.geometry

        self.game.show_study()
        self.assertLess(self.game.geometry.tile, match_geometry.tile)
        self.draw()
        self.click_at(window_point(self.game.geometry.bounds(square).center))
        self.assertIsNone(self.game.preview)
        self.click_at(window_point(self.game.geometry.bounds(square).center))
        self.assertEqual(self.game.preview, square)
        self.game.show_match()
        self.assertEqual(self.game.geometry, match_geometry)
        self.assertEqual(session.latest.sequence, 1)

    def test_motion_preferences_share_the_same_result_and_animation_token_path(self):
        row = [Cell.EMPTY, Cell.WHITE, *([Cell.BLACK] * 6)]
        initial = Position.from_rows([row, *([[Cell.BLACK] * 8] * 7)])
        outcomes = []
        durations = {}
        for mode in MotionMode:
            with self.subTest(mode=mode):
                self.game = GameUI(self.runtime, self.directory, session=GameSession.start(initial))
                self.game.change_preferences(motion=mode, volume=0)
                self.game.play_square((0, 0))
                self.assertEqual(self.game.session.phase, MatchPhase.FINISHED)
                if mode is MotionMode.NONE:
                    self.assertIsNone(self.game.animation)
                    self.assertIsNone(self.game.session.animation_token)
                else:
                    durations[mode] = self.game.animation.duration_ms
                    self.assertIsNotNone(self.game.session.animation_token)
                    if mode is MotionMode.REDUCED:
                        with patch("reversi_ex.presentation.game_view.draw_board") as draw_board:
                            self.draw()
                        self.assertIsNone(draw_board.call_args.kwargs["animation"])
                    self.key(pygame.K_SPACE)
                    self.assertIsNone(self.game.session.animation_token)
                view = self.game.session.latest
                outcomes.append((view.position, view.result, self.game.session.reward.exp))
        self.assertTrue(all(outcome == outcomes[0] for outcome in outcomes))
        self.assertGreater(durations[MotionMode.NORMAL], durations[MotionMode.FAST])
        self.assertGreater(durations[MotionMode.FAST], durations[MotionMode.REDUCED])

    def test_study_forward_animation_and_feedback_reset_after_reloading_same_match(self):
        session = GameSession.start(settings=MatchSettings(white=None))
        self.game = GameUI(self.runtime, self.directory, session=session)
        self.game.change_preferences(volume=0)
        self.game.play_square((3, 2))
        normal_duration = self.game.animation.duration_ms
        self.click("save")
        with patch.object(self.game.feedback, "clear", wraps=self.game.feedback.clear) as clear:
            self.click("load")
            clear.assert_called_with(reset_move=True)
        self.assertEqual(self.game.session.match_id, session.match_id)
        self.click("review")
        self.click("study-new")
        self.click("history-0")
        self.assertIsNone(self.game.animation_for_display(1))
        self.click("history-2")
        animation = self.game.animation_for_display(2)
        self.assertLess(animation.duration_ms, normal_duration)
        self.assertIsNone(self.game.session.animation_token)
        self.assertEqual(self.game.session.latest.sequence, 1)
        self.assertIsNone(self.game.animation_for_display(2 + animation.duration_ms))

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
        self.click("study-new")
        self.assertTrue(self.game.in_study)
        self.wait_for(lambda: self.game.analysis_reply is not None)
        self.assertEqual(self.game.analysis_reply.request.document_id, self.game.study.document_id)
        self.assertNotEqual(self.game.analysis_reply.request.document_id, reply.request.document_id)

        game_position = self.game.session.latest.position
        parent = self.game.study.selected_node
        candidate = self.game.analysis_reply.result.candidates[0].move
        self.click(f"research-candidate-{candidate}")
        self.assertEqual(self.game.study.selected_node, parent)
        self.assertNotEqual(self.game.display.position, parent.position)
        self.assertEqual(self.game.study.nodes, self.game.study.mainline)
        self.click("research-branch")
        branch = self.game.study.selected_node
        document_id = self.game.study.document_id
        self.assertEqual(branch.parent_id, parent.node_id)
        self.assertEqual(self.game.session.latest.position, game_position)
        self.click("match-tab")
        self.click("review")
        self.click(f"study-open-{document_id}")
        self.assertIn(branch, self.game.study.nodes)
        self.assertEqual(self.game.study.selected_node, branch)
        self.click("save")

        self.game.show_match()
        self.game.session.end()
        self.game = GameUI(self.runtime, self.directory)
        self.click("study-tab")
        self.click("load")
        self.assertEqual(self.game.study.selected_node, branch)
        self.assertEqual(self.game.analysis_config.profile.difficulty_id, DifficultyId.EASY)
        self.key(pygame.K_HOME)
        self.key(pygame.K_END)
        self.assertEqual(self.game.study.selected_node, branch)
        self.click("research-mainline")
        self.assertEqual(self.game.study.selected_node, parent)
        self.assertFalse(self.game.can_history_forward)
        self.key(pygame.K_END)
        self.assertEqual(self.game.study.selected_node, self.game.study.mainline[-1])

    def test_match_reopens_saved_studies_and_creates_a_separate_copy_of_advanced_play(self):
        session = GameSession.start(mode=Mode.CORNER_WALLS, settings=MatchSettings(white=None), animate=False)
        self.game = GameUI(self.runtime, self.directory, session=session)
        self.draw()
        first, older_move, newer_move = (move.coordinate for move in legal_moves(session.initial_position)[:3])
        self.click_at(self.game.geometry.bounds(first).center)
        self.click("history-0")
        self.click("review")
        self.assertTrue(self.game.paused)
        self.key(pygame.K_ESCAPE)
        self.assertFalse(self.game.paused)
        self.assertFalse(self.game.in_study)
        self.assertEqual(session.displayed.sequence, 0)

        studies = []
        for name, tag, branch_move in (("先の研究", "序盤", older_move), ("後の研究", "候補比較", newer_move)):
            self.click("review")
            self.click("study-new")
            self.assertEqual(self.game.study.selected_node.node_id, 0)
            self.click_at(self.game.geometry.bounds(branch_move).center)
            self.click("research-branch")
            self.click("research-library")
            self.click("research-library-view")
            self.edit_study_field("name", name)
            self.edit_study_field("tags", tag)
            self.click("research-library-save")
            studies.append(self.game.study)
            self.click("match-tab")
        older, newer = studies
        self.assertNotEqual(older.document_id, newer.document_id)
        self.assertEqual(older.mainline, newer.mainline)
        self.assertNotEqual(older.selected_node.position, newer.selected_node.position)

        self.click("history-3")
        self.assertFalse(self.game.paused)
        next_move = legal_moves(session.latest.position)[0].coordinate
        self.click_at(self.game.geometry.bounds(next_move).center)
        self.click("history-0")
        self.click("save")
        match_path = self.directory / "match.json"
        recorded_match = match_path.read_bytes()
        self.game = GameUI(self.runtime, self.directory)
        self.click("study-tab")
        self.click("research-library")
        self.click("research-library-save")
        unrelated = self.game.study
        self.assertIsNone(unrelated.source_match_id)
        self.click("match-tab")
        self.game = GameUI(self.runtime, self.directory)
        self.click("load")
        session = self.game.session
        original = session.history, session.displayed, session.settings, session.reward
        library = StudyLibrary(self.directory)
        self.assertEqual([item.document_id for item in library.search(source_match_id=session.match_id)],
                         [newer.document_id, older.document_id])

        self.click("review")
        self.assertTrue(self.game.match_study_dialog.match_has_advanced)
        self.assertEqual(self.game.match_study_dialog.latest_saved.document_id, newer.document_id)
        self.assertNotIn(unrelated.document_id, tuple(item.document_id for item in self.game.match_study_dialog.choices))
        self.click(f"study-open-{newer.document_id}")
        self.assertEqual(self.game.display.position, newer.selected_node.position)
        self.assertEqual(self.game.study.nodes, newer.nodes)
        self.assertEqual(self.game.study.metadata.tags, ("候補比較",))

        self.click("match-tab")
        self.click("review")
        self.click(f"study-open-{older.document_id}")
        self.assertEqual(self.game.study.selected_node, older.selected_node)
        self.assertEqual(self.game.study.metadata.tags, ("序盤",))

        self.click("match-tab")
        self.click("review")
        self.click("study-new")
        extended = self.game.study
        self.assertEqual(extended.source_match_id, session.match_id)
        self.assertNotIn(extended.document_id, (older.document_id, newer.document_id))
        self.assertEqual(extended.mainline[-1].position, session.latest.position)
        self.assertEqual(extended.selected_node.position, session.displayed.position)
        self.assertEqual(extended.nodes, extended.mainline)
        self.assertEqual((session.history, session.displayed, session.settings, session.reward), original)
        self.click("research-library")
        self.click("research-library-save")
        self.assertEqual(library.open_for_match(session.match_id).document_id, extended.document_id)
        self.assertEqual(match_path.read_bytes(), recorded_match)
        for study in studies:
            reopened = library.load(study.document_id)
            self.assertEqual(reopened.nodes, study.nodes)
            self.assertEqual(reopened.selected_node, study.selected_node)
            self.assertEqual(reopened.metadata, study.metadata)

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

    def test_crashed_ex_can_resume_from_the_compact_board(self):
        from tests.test_runtime import ex_native_process_exit

        with patch("reversi_ex.ai.runtime._ex_worker", ex_native_process_exit):
            self.click("new")
            self.click("ai-1")
            self.click("human-2")
            self.choose_profile("profile-1", EngineId.EX, DifficultyId.VERY_HARD)
            self.click("confirm-setup")
            self.wait_for(lambda: self.game.can_retry_ex)
        self.assertEqual(self.game.session.latest.sequence, 0)
        if self.game.info_open:
            self.game.toggle_info()
        self.click("seat-retry-ex")
        self.wait_for(lambda: self.game.session.latest.last_move is not None)
        self.assertEqual(self.game.session.events[-1].search.backend, "ex-python-fallback")
        self.assertFalse(self.game.can_retry_ex)

    def test_missing_native_executable_waits_for_an_explicit_change(self):
        runtime = SearchRuntime(bridge_path=self.directory / "missing-native.exe")
        self.addCleanup(runtime.wait_closed)
        self.addCleanup(runtime.close)
        self.game = GameUI(runtime, self.directory)
        self.click("new")
        self.click("ai-1")
        self.click("human-2")
        self.choose_profile("profile-1", EngineId.EGAROUCID, DifficultyId.MASTER)
        self.click("confirm-setup")
        self.wait_for(lambda: self.game.can_switch_failed_seat)
        self.assertEqual(self.game.session.ai_reply.status, "bridge_missing")
        self.assertIn("Egaroucid", self.game.match_status)
        self.assertEqual(self.game.session.latest.sequence, 0)
        self.assertEqual(self.game.session.settings.black.profile.engine_id, EngineId.EGAROUCID)

        self.click("seat-use-ex")
        self.assertEqual(self.game.session.settings.black.profile.engine_id, EngineId.EX)
        self.assertEqual(self.game.session.settings.black.profile.difficulty_id, DifficultyId.MASTER)
        self.assertIsInstance(self.game.session.events[0], AiConfigurationChanged)

    def test_mode_setup_uses_the_preset_and_retains_each_modes_settings(self):
        self.click("new")
        self.click("width-dec")
        self.click("height-inc")
        self.click("human-2")
        self.click("victory-least")
        self.click("mode-corner_walls")
        # Old setups can already contain an incompatible seat.
        self.game.settings.choices = replace(
            self.game.settings.choices, white=AiSeatConfig.choose(EngineId.EGAROUCID, DifficultyId.HARD),
        )
        self.click("confirm-setup")
        self.assertIn("without walls", self.game.settings.issues[Cell.WHITE])
        self.assertIs(self.game.settings.choices.white.profile.engine_id, EngineId.EGAROUCID)
        self.click("setup-use-ex")
        self.assertIs(self.game.session.mode, Mode.CORNER_WALLS)
        self.assertEqual(self.game.session.initial_position.topology.wall_mask.count(1), 4)
        self.assertIs(self.game.session.settings.white.profile.difficulty_id, DifficultyId.HARD)

        self.click("new")
        self.click("mode-normal")
        self.click("confirm-setup")
        pos = self.game.session.initial_position
        self.assertEqual((pos.topology.width, pos.topology.height, pos.victory), (7, 9, Victory.LEAST))
        self.assertIsNone(self.game.session.settings.white)
        self.assertEqual(pos.cell_at((2, 3)), Cell.WHITE)

        self.click("new")
        self.click("mode-least")
        self.assertIs(self.game.setup.victory, Victory.LEAST)
        self.game.change_dimensions(5, 8)
        self.assertEqual(self.game.setup.width, 8)
        self.game.change_dimensions(8, 33)
        self.assertEqual(self.game.setup.height, 8)
        self.click("mode-river64")
        self.click("confirm-setup")
        topology = self.game.session.initial_position.topology
        self.assertEqual((topology.width, topology.height), (64, 32))
        self.assertEqual([topology.wall_mask[y*64:(y+1)*64].count(0) for y in range(32)],
                         [0]*12 + [64]*8 + [0]*12)
        self.click("save")
        self.game = GameUI(self.runtime, self.directory)
        self.click("load")
        self.assertIs(self.game.session.mode, Mode.RIVER64)
        self.click("new")
        self.click("mode-normal")
        self.assertEqual((self.game.setup.width, self.game.setup.height), (7, 9))
        self.click("defaults")
        self.assertEqual((self.game.setup.width, self.game.setup.height, self.game.setup.victory),
                         (8, 8, Victory.MOST))

    def test_setup_dimension_entry_preserves_valid_dimensions_until_commit(self):
        self.click("new")
        self.click("dimension-width")
        self.game.handle(pygame.event.Event(pygame.TEXTEDITING, text="７", start=0, length=1), self.viewport)
        self.key(pygame.K_RETURN)
        self.assertEqual(self.game.setup.width, 8)
        self.game.handle(pygame.event.Event(pygame.TEXTINPUT, text="７"), self.viewport)
        self.key(pygame.K_RETURN)
        self.assertEqual(self.game.setup_position.topology.width, 7)

        for _ in range(3):
            self.draw()
            self.key(pygame.K_TAB)
        self.assertEqual(self.game.skin.focus, "dimension-height")
        self.game.handle(pygame.event.Event(pygame.TEXTINPUT, text="９"), self.viewport)
        self.assertEqual(self.game.setup_position.topology.height, 8)
        self.click("width-inc")
        topology = self.game.setup_position.topology
        self.assertEqual((topology.width, topology.height), (8, 9))

        self.click("dimension-width")
        for invalid in ("3", "33", "1234", "1\n2", "9px", ""):
            with self.subTest(invalid=invalid):
                self.key(pygame.K_BACKSPACE)
                self.game.handle(pygame.event.Event(pygame.TEXTINPUT, text=invalid), self.viewport)
                self.click("confirm-setup")
                self.assertEqual(self.game.setup.width, 8)
                self.assertTrue(self.game.settings.dimension_edit.invalid)
                self.key(pygame.K_a, pygame.KMOD_CTRL)
        self.key(pygame.K_ESCAPE)
        self.assertIsNone(self.game.settings.dimension_edit)
        self.click("mode-river64")
        self.draw()
        keys = {button.key for button in self.game.skin.buttons}
        self.assertTrue(keys.isdisjoint(("dimension-width", "dimension-height", "width-inc", "height-dec")))
        self.assertEqual((self.game.setup.width, self.game.setup.height, self.game.setup.victory),
                         (64, 32, Victory.MOST))

    def test_editor_trial_past_branch_and_original_draft_are_independent(self):
        self.click("new")
        self.click("mode-sandbox")
        self.click("human-2")
        self.click("width-inc")
        self.click("confirm-setup")
        self.assertTrue(self.game.in_editor)
        draft = self.game.editor.draft
        self.click("try")
        self.assertTrue(self.game.in_editor)
        self.assertFalse(draft.in_trial)
        self.click("stamp")
        original = draft.position
        self.assertTrue(draft.dirty)
        self.click("try")
        self.assertFalse(self.game.in_editor)
        self.assertTrue(draft.in_trial)
        parent = self.game.session
        for _ in range(2):
            square = legal_moves(self.game.session.latest.position)[0].coordinate
            self.click_at(self.game.geometry.bounds(square).center)
            self.key(pygame.K_SPACE)
        self.click("history-1")
        shown = parent.displayed
        self.assertNotEqual(shown.position, parent.latest.position)
        with patch("pygame.scrap.put_text") as copy:
            self.click("copy-position")
            copied, = copy.call_args.args
        self.assertEqual(parse_legacy_board(copied, side_to_move=shown.position.side_to_move), shown.position)
        with patch("pygame.scrap.put_text", side_effect=pygame.error("Clipboard unavailable")) as copy:
            self.click("copy-position")
            copy.assert_called_once()
            self.click("export-position")
            with patch.object(self.game.skin, "paragraph", wraps=self.game.skin.paragraph) as draw_text:
                self.draw()
            self.assertTrue(any("生成seed" in call.args[1] for call in draw_text.call_args_list))
            self.click("export-text-confirm")
            copy.assert_called_once()
            path = self.game.legacy_export.path
            self.assertEqual(path.parent, self.directory / "exports")
            self.assertTrue(path.name.startswith("ex-move-1-"))
            self.assertEqual(parse_legacy_board(path.read_text(encoding="utf-8"),
                                                side_to_move=shown.position.side_to_move), shown.position)
            self.click("export-text-close")
        self.assertEqual(parent.displayed, shown)
        self.click("retry-trial")
        self.assertNotEqual(parent.match_id, self.game.session.match_id)
        self.assertEqual(self.game.session.trial_parent.match_id, parent.match_id)
        self.assertEqual(self.game.session.trial_parent.sequence, shown.sequence)
        self.assertEqual(self.game.session.latest.position, shown.position)
        self.assertEqual(len(tuple((self.directory / "matches").glob("*.json"))), 1)
        self.click("restore-draft")
        self.assertEqual(draft.position, original)
        self.assertTrue(draft.dirty)
        self.click("exit")
        self.click("edit-position")
        self.assertEqual(draft.position, shown.position)
        self.click("undo")
        self.assertEqual(draft.position, original)

    def test_sandbox_setup_previews_crop_and_keeps_expansion_immediate(self):
        self.click("editor-tab")
        self.click("paint-wall")
        draft = self.game.editor.draft
        self.click_at(self.game.editor.board.geometry.bounds((7, 7)).center)
        original = draft.position
        self.assertIs(original.cell_at((7, 7)), Cell.WALL)
        self.click("exit")
        for confirm in (False, True):
            self.click("new")
            self.click("mode-sandbox")
            self.click("width-dec")
            self.click("height-inc")
            self.click("confirm-setup")
            self.assertIs(draft.position, original)
            board = self.game.editor.board
            with patch.object(board, "draw", wraps=board.draw) as draw_board:
                self.draw()
            self.assertEqual(draw_board.call_args.args[-1], (7, 9))
            self.click("dialog-confirm" if confirm else "dialog-cancel")
            if not confirm:
                self.assertIs(draft.position, original)
                self.click("exit")
        self.assertEqual((draft.position.topology.width, draft.position.topology.height), (7, 9))
        self.click("undo")
        self.assertIs(draft.position, original)
        self.click("exit")
        self.click("new")
        self.click("width-inc")
        self.click("confirm-setup")
        self.draw()
        self.assertNotIn("dialog-confirm", {button.key for button in self.game.skin.buttons})
        self.assertEqual(draft.position.topology.width, 9)
        self.assertIs(draft.position.cell_at((7, 7)), Cell.WALL)
        self.assertIs(draft.position.cell_at((8, 7)), Cell.EMPTY)

    def test_master_budget_reaches_setup_requests_and_is_saved_for_both_engines(self):
        self.click("new")
        self.click("profile-2")
        self.click("difficulty-master")
        self.assertEqual(self.game.picker[0].budget_ms, 6000)
        self.click("master-budget-10000")
        self.click("engine-egaroucid")
        self.assertEqual(self.game.picker[0].budget_ms, 3000)
        self.click("master-budget-1000")
        self.click("engine-ex")
        self.assertEqual(self.game.picker[0].budget_ms, 10000)
        self.click("engine-egaroucid")
        self.click("difficulty-easy")
        self.assertEqual(self.game.picker[0].budget_ms, 200)
        self.draw()
        self.assertNotIn("master-budget-1000", {button.key for button in self.game.skin.buttons})
        self.click("difficulty-master")
        self.assertEqual(self.game.picker[0].budget_ms, 1000)
        self.click("choose-profile")
        self.click("confirm-setup")
        self.assertEqual(self.game.session.settings.white.profile.budget_ms, 1000)
        opening = legal_moves(self.game.session.latest.position)[0].coordinate
        self.click_at(self.game.geometry.bounds(opening).center)
        self.key(pygame.K_SPACE)
        with (patch.object(self.runtime, "prepare_native", return_value=None),
              patch.object(self.runtime, "submit", return_value=False) as submit):
            self.game.update(self.now)
        request, = submit.call_args.args
        self.assertIs(request.profile.engine_id, EngineId.EGAROUCID)
        self.assertEqual(request.profile.budget_ms, 1000)
        self.click("analysis-visibility")
        self.click("analysis-profile")
        self.click("master-budget-3000")
        with patch.object(self.runtime, "prepare_native", return_value=None):
            self.click("choose-profile")
        self.assertEqual(self.game._match_request.profile.budget_ms, 3000)
        self.game = GameUI(self.runtime, self.directory, start_home=True)
        self.click("home-play")
        self.assertEqual(self.game.settings.choices.white.profile.budget_ms, 1000)
        self.assertEqual(self.game.settings.choices.analysis.profile.budget_ms, 3000)

    def test_setup_localizes_incompatible_walls_at_render_time(self):
        self.click("new")
        self.click("mode-corner_walls")
        self.click("profile-2")
        self.click("engine-egaroucid")
        self.draw()
        self.assertNotIn("choose-profile", {button.key for button in self.game.skin.buttons})
        reason = "Egaroucid requires a board without walls."
        with patch.object(self.game.skin, "paragraph", wraps=self.game.skin.paragraph) as draw_text:
            self.draw()
            japanese = {call.args[1] for call in draw_text.call_args_list}
            draw_text.reset_mock()
            self.game.skin.language_id = "en"
            self.draw()
            english = {call.args[1] for call in draw_text.call_args_list}
        self.assertIn("Egaroucidは壁のある盤面に対応していません。", japanese)
        self.assertFalse(any(reason in label for label in japanese))
        self.assertIn(reason, english)
        self.click("picker-use-ex")
        self.click("choose-profile")
        self.click("confirm-setup")
        self.assertIs(self.game.session.mode, Mode.CORNER_WALLS)

    def test_profile_warning_uses_its_own_space_at_maximum_text_size(self):
        self.game.skin.text_scale = 1.5
        self.click("new")
        self.click("profile-2")
        self.click("difficulty-master")
        self.assertEqual(self.game.picker[0].engine_version, EX_NATIVE_VERSION)
        self.draw()
        self.assertNotIn("ex-native", {button.key for button in self.game.skin.buttons})
        self.click("picker-details")

        def check_warning(expected, controls):
            with patch.object(self.game.skin, "paragraph", wraps=self.game.skin.paragraph) as render:
                self.draw()
            warning, = [call.args[2] for call in render.call_args_list if call.args[1] == expected]
            buttons = {button.key: button.rect for button in self.game.skin.buttons}
            for key in controls:
                self.assertFalse(warning.colliderect(buttons[key]), key)
                self.assertTrue(self.canvas.get_rect().contains(buttons[key]), key)

        for language in ("ja", "en"):
            self.game.skin.language_id = language
            with patch.object(self.runtime, "ex_fallback_only", return_value=True):
                warning = self.game.profile_warning(self.game.picker[0])
                self.assertIn("Python", warning)
                check_warning(warning, ("picker-details", "ex-native", "ex-standard", "ex-experiment", "choose-profile"))

        self.click("engine-egaroucid")
        for status in ("bridge_missing", "eval_initialization_failed", "launch_failed"):
            with self.subTest(status=status), patch.object(self.runtime, "native_profile_status", return_value=status):
                check_warning(self.game._engine_status_text(status), ("picker-use-ex", "choose-profile"))

    def test_match_analysis_uses_human_view_and_keeps_candidate_rank(self):
        self.click("new")
        self.click("ai-1")
        self.click("human-2")
        self.click("confirm-setup")
        self.assertIs(self.game.active_color, Cell.BLACK)
        self.game.skin.language_id = "en"
        self.click("analysis-visibility")
        request = self.game._match_request
        result = EngineResult(
            (
                ExCandidate((3, 2), 8, value_kind="exact_disc_difference", scoring_id="actual_discs",
                            depth=3, bound="exact", completeness="exact"),
                ExCandidate((2, 3), 3, value_kind="ex_points", scoring_id="ex_pt_v2_most",
                            depth=3, bound="upper", completeness="estimated"),
            ),
            "terminal_line_disc_difference", Cell.BLACK, "actual_discs", "search", "partial", 3,
            score=8, bound="lower",
        )
        reply = SearchReply(request, "partial", result)
        with (patch.object(GameUI, "analysis_reply", new_callable=PropertyMock, return_value=reply),
              patch.object(self.game.skin, "text", wraps=self.game.skin.text) as draw_text,
              patch.object(self.game.skin, "button", wraps=self.game.skin.button) as draw_button):
            self.draw()
        self.assertIn("White view  ≤ -8 actual discs · resolved line", {call.args[1] for call in draw_text.call_args_list})
        labels = [call.args[2] for call in draw_button.call_args_list if call.args[1].startswith("candidate-")]
        self.assertEqual(labels, ["D3  -8 exact discs", "C4  ≥ -3 pt"])
        self.assertEqual(result.score, 8)
        self.assertEqual(result.bound, "lower")

    def test_explicit_ex_analysis_switch_preserves_requested_actual_discs(self):
        position = parse_legacy_board(".WB#\n####\n####\n####")
        config = AnalysisConfig.choose("egaroucid", "easy", visible=True, scoring_id="actual_discs")
        session = GameSession.start(position, settings=MatchSettings(white=None, analysis=config))
        self.game = GameUI(self.runtime, self.directory, session=session)
        self.click("analysis-use-ex")
        self.assertIs(self.game.analysis_config.profile.engine_id, EngineId.EX)
        self.assertEqual(self.game._match_request.scoring_id, "actual_discs")
        self.wait_for(lambda: self.game.analysis_reply is not None)
        reply = self.game.analysis_reply
        self.assertIsNotNone(reply.result, reply.error)
        self.assertEqual(reply.result.scoring_id, "actual_discs")

    def test_match_analysis_shows_unsupported_scoring_before_native_initialization(self):
        config = AnalysisConfig.choose("egaroucid", "easy", visible=True, scoring_id="actual_discs")
        session = GameSession.start(settings=MatchSettings(analysis=config))
        self.game = GameUI(self.runtime, self.directory, session=session)
        self.game.skin.language_id = "en"
        with patch.object(self.runtime, "prepare_native", return_value="eval_initialization_failed") as prepare:
            self.game.update(self.now)
        prepare.assert_not_called()
        self.assertEqual(self.game.analysis_config, config)
        self.assertIn("does not support this scoring policy", self.game.analysis_status)

    def test_repeated_and_chained_research_launches_restore_exact_match_and_cold_saved_source(self):
        settings = MatchSettings(white=None)
        source = GameSession.start(settings=settings, animate=False)
        source.submit_move((3, 2))
        source.change_analysis(AnalysisConfig.choose("ex", "hard"))
        source.show_first()
        source.pause()
        snapshot = (source.history, source.displayed, source.settings, source.phase)
        self.game = GameUI(self.runtime, self.directory, session=source)
        self.click("review")
        self.click("study-new")
        study = self.game.study
        self.game.save()
        self.game.play_study_position(study.origin())
        first = self.game.session
        self.click("study-tab")
        self.game.play_study_position(study.origin())
        second = self.game.session
        self.assertEqual(first.study_source, second.study_source)
        self.assertNotEqual(first.match_id, second.match_id)
        self.click("review")
        self.click("study-new")
        descendant_study = self.game.study
        self.game.play_study_position(descendant_study.origin())
        third = self.game.session
        self.assertEqual(third.study_source.document_id, descendant_study.document_id)
        self.assertEqual(len({source.match_id, first.match_id, second.match_id, third.match_id}), 4)
        self.click("study-tab")
        self.click("match-tab")
        self.assertIs(self.game.session, second)

        self.game.open_home_study(study.document_id)
        self.click("match-tab")
        self.assertIs(self.game.session, source)
        self.assertEqual((source.history, source.displayed, source.settings, source.phase), snapshot)
        self.assertFalse(source.can_move)
        self.assertEqual(self.game.ledger.total, 0)

        save_match(self.directory / "match.json", third)
        self.game = GameUI(self.runtime, self.directory, start_home=True)
        self.game.open_home_study(study.document_id)
        self.click("match-tab")
        self.assertEqual(self.game.session.match_id, source.match_id)
        loaded = self.game.session
        self.assertEqual((loaded.history, loaded.displayed, loaded.settings, loaded.phase), snapshot)

        archive = match_record_path(self.directory, source.match_id)
        for corrupt in (False, True):
            if corrupt:
                archive.write_text("{", encoding="utf-8")
            else:
                archive.unlink()
            self.game = GameUI(self.runtime, self.directory, start_home=True)
            self.game.open_home_study(study.document_id)
            self.click("match-tab")
            self.assertTrue(self.game.in_study)
            self.assertEqual(self.game.study.document_id, study.document_id)
            self.assertTrue(self.game.notice)

    def test_stale_continue_and_study_restore_use_the_settled_terminal_checkpoint(self):
        opening = parse_legacy_board(".WB#\n####\n####\n####")
        source = GameSession.start(opening, animate=False)
        self.game = GameUI(self.runtime, self.directory, session=source)
        self.click("save")
        slot = self.directory / "match.json"
        study = StudyDocument.from_match(source)
        StudyLibrary(self.directory).save(study)
        source.change_ai(Cell.WHITE, AiSeatConfig.choose("ex", "hard"))
        self.game.play_square((0, 0))
        reward = source.reward
        archive = match_record_path(self.directory, source.match_id)
        save_match(archive, source)
        stale = load_match(slot)
        self.assertIs(stale.phase, MatchPhase.ACTIVE)
        save_match(slot, stale)

        with self.subTest(via="same process"):
            self.click("load")
            self.assertIs(self.game.session, source)
            self.assertFalse(source.can_move)
        for via_study in (False, True):
            with self.subTest(via_study=via_study):
                self.game = GameUI(self.runtime, self.directory, start_home=True)
                if via_study:
                    self.game.open_home_study(study.document_id)
                    self.click("match-tab")
                else:
                    self.click("home-continue")
                restored = self.game.session
                self.assertEqual(restored.match_id, source.match_id)
                self.assertEqual(restored.history, source.history)
                self.assertEqual(restored.settings, source.settings)
                self.assertIs(restored.phase, MatchPhase.FINISHED)
                self.assertFalse(restored.can_move)
                self.assertEqual(self.game.ledger.total, reward.exp)
                self.click("rematch")
                self.assertNotEqual(self.game.session.match_id, source.match_id)
                self.assertEqual(self.game.ledger.total, reward.exp)

    def test_settled_legacy_slot_without_terminal_record_fails_recoverably(self):
        source = GameSession.start(parse_legacy_board(".WB#\n####\n####\n####"), animate=False)
        slot = self.directory / "match.json"
        save_match(slot, source)
        study = StudyDocument.from_match(source)
        StudyLibrary(self.directory).save(study)
        source.submit_move((0, 0))
        self.game.ledger.award(source.reward)
        self.game = GameUI(self.runtime, self.directory, start_home=True)
        self.game.skin.language_id = "en"
        self.click("home-continue")
        self.assertTrue(self.game.in_home)
        self.assertFalse(self.game.has_match)
        self.assertIn("final record is unavailable", self.game.notice)
        self.game.open_home_study(study.document_id)
        self.click("match-tab")
        self.assertTrue(self.game.in_study)
        self.assertIn("source match is unavailable", self.game.notice)
        save_match(match_record_path(self.directory, source.match_id), source)
        self.click("match-tab")
        self.assertEqual(self.game.session.history, source.history)
        self.assertEqual(self.game.ledger.total, source.reward.exp)

    def test_setup_and_linked_study_editor_release_suspension_only_in_match(self):
        for explicitly_paused in (False, True):
            with self.subTest(explicitly_paused=explicitly_paused):
                source = GameSession.start(settings=MatchSettings(white=None), animate=False)
                self.game = GameUI(self.runtime, self.directory, session=source)
                if explicitly_paused:
                    self.click("pause")
                self.click("new")
                self.click("mode-sandbox")
                self.click("confirm-setup")
                self.assertTrue(self.game.in_editor)
                self.assertFalse(source.can_move)
                self.click("exit")
                self.assertEqual(source.can_move, not explicitly_paused)
                self.click("review")
                self.click("study-new")
                self.click("research-edit")
                self.click("exit")
                self.assertTrue(self.game.in_study)
                self.assertFalse(source.can_move)
                self.click("match-tab")
                self.assertIs(self.game.session, source)
                if explicitly_paused:
                    self.assertIs(source.phase, MatchPhase.PAUSED)
                    self.click("pause")
                self.game.play_square((3, 2))
                self.assertEqual(source.latest.last_move.move.coordinate, (3, 2))

    def test_trial_editor_exits_archive_even_without_a_move_and_retry_with_draft_intact(self):
        for editor_button in ("restore-draft", "edit-position"):
            with self.subTest(editor_button=editor_button):
                self.game = GameUI(self.runtime, self.directory)
                self.click("editor-tab")
                draft = self.game.editor.draft
                draft.edit_displayed(parse_legacy_board("....\n.WB.\n.BW.\n...."))
                draft.set_starting_color(None)
                draft.set_starting_color(Cell.WHITE)
                self.assertTrue(draft.undo())
                snapshot = draft.state, draft.can_undo, draft.can_redo
                self.click("try")
                trial = self.game.session
                if editor_button == "edit-position":
                    self.game.play_square(legal_moves(trial.latest.position)[0].coordinate)
                    self.click("history-0")
                    self.assertFalse(trial.at_latest)
                else:
                    self.assertEqual(trial.events, ())
                shown = trial.displayed
                archive = match_record_path(self.directory, trial.match_id)
                with patch("reversi_ex.storage.match_records.write_json", side_effect=OSError("disk full")):
                    self.click(editor_button)
                self.assertFalse(self.game.in_editor)
                self.assertIs(self.game.session, trial)
                self.assertEqual(trial.displayed, shown)
                self.assertEqual(draft.state, snapshot[0])
                self.assertTrue(draft.in_trial)
                self.assertIn("disk full", self.game.notice)
                self.assertFalse(archive.exists())
                self.click(editor_button)
                self.assertTrue(self.game.in_editor)
                if editor_button == "edit-position":
                    self.assertTrue(draft.undo())
                self.assertEqual((draft.state, draft.can_undo, draft.can_redo), snapshot)
                self.assertEqual(load_match(archive).displayed, shown)
                self.game = GameUI(self.runtime, self.directory, start_home=True)
                self.click("home-records")
                self.click(f"home-record-{archive.stem}")
                self.assertEqual(self.game.study.source_match_id, trial.match_id)
                self.assertEqual(self.game.study.initial_position, shown.position)

    def test_cold_study_derivation_uses_source_seats_or_requires_explicit_confirmation(self):
        board = parse_legacy_board("....\n.WB.\n.BW.\n....")
        source = GameSession.start(board, settings=MatchSettings(white=None), animate=False)
        study = StudyDocument.from_match(source)
        StudyLibrary(self.directory).save(study)
        archive = match_record_path(self.directory, source.match_id)
        save_match(archive, source)
        other = GameSession.start()
        save_match(self.directory / "match.json", other)
        self.game = GameUI(self.runtime, self.directory, start_home=True)
        self.game.open_home_study(study.document_id)
        self.click("research-play")
        child = self.game.session
        self.assertNotEqual(child.match_id, source.match_id)
        self.assertEqual(child.settings, source.settings)
        self.assertEqual(child.study_source.document_id, study.document_id)
        self.assertEqual(self.game.ledger.total, 0)

        archive.unlink()
        self.game = GameUI(self.runtime, self.directory, session=other)
        self.game.open_home_study(study.document_id)
        self.click("research-play")
        self.assertIs(self.game.session, other)
        self.assertTrue(self.game.in_study)
        self.click("close-setup")
        self.assertIs(self.game.session, other)
        self.click("research-play")
        self.click("profile-2")
        self.click("engine-egaroucid")
        self.assertIs(self.game.session, other)
        self.assertIn("8×8", self.game.profile_incompatibility(self.game.picker[0]))
        self.click("close-picker")
        self.click("human-2")
        self.click("confirm-setup")
        self.assertNotEqual(self.game.session.match_id, other.match_id)
        self.assertIsNone(self.game.session.settings.white)
        self.assertEqual(self.game.session.study_source.document_id, study.document_id)

    def test_trial_archive_and_reward_failures_preserve_exact_trial_until_retry(self):
        opening = parse_legacy_board(".WB#\n####\n####\n####")
        self.game.open_editor()
        draft = self.game.editor.draft
        draft.edit_displayed(opening)
        draft.set_starting_color(None)
        self.assertTrue(draft.undo())
        original_draft = draft.state
        self.click("try")
        trial = self.game.session
        self.assertIs(trial.mode, Mode.SANDBOX)
        archive = match_record_path(self.directory, trial.match_id)
        with patch.object(self.game.ledger, "award", side_effect=OSError("EXP is unavailable")):
            self.game.play_square((0, 0))
            self.click("rematch")
            self.assertIs(self.game.session, trial)
            self.assertTrue(self.game.can_restore_draft)
        trial.change_analysis(AnalysisConfig.choose("ex", "master", visible=True))
        with patch("reversi_ex.storage.match_records.write_json", side_effect=OSError("match is unavailable")):
            self.click("rematch")
            self.assertIs(self.game.session, trial)
            self.assertEqual(self.game.ledger.total, 0)

        self.click("rematch")
        self.assertNotEqual(self.game.session.match_id, trial.match_id)
        self.assertEqual(load_match(archive).history, trial.history)
        self.assertEqual(self.game.ledger.total, trial.reward.exp)
        self.click("restore-draft")
        self.assertEqual(self.game.editor.draft.state, original_draft)
        self.assertTrue(self.game.editor.draft.can_undo)
        self.assertTrue(self.game.editor.draft.can_redo)

    def test_ordinary_rematch_retries_first_failed_terminal_award(self):
        opening = parse_legacy_board(".WB#\n####\n####\n####")
        match = GameSession.start(opening)
        self.game = GameUI(self.runtime, self.directory, session=match)
        with patch.object(self.game.ledger, "award", side_effect=OSError("EXP is unavailable")):
            self.game.play_square((0, 0))
            self.assertEqual(self.game.ledger.total, 0)
            archive = load_match(match_record_path(self.directory, match.match_id))
            self.assertEqual(archive.history, match.history)
            self.assertEqual(archive.reward, match.reward)
            self.click("rematch")
            self.assertIs(self.game.session, match)
        self.click("rematch")
        self.assertNotEqual(self.game.session.match_id, match.match_id)
        self.assertEqual(self.game.ledger.total, match.reward.exp)
        self.assertFalse(self.game.ledger.award(match.reward))

    def test_trial_relaunch_from_history_blocks_on_unpaid_reward_and_keeps_cursor(self):
        opening = parse_legacy_board(".WB#\n####\n####\n####")
        self.game.open_editor()
        self.game.editor.draft.edit_displayed(opening)
        self.click("try")
        trial = self.game.session
        with patch.object(self.game.ledger, "award", side_effect=OSError("EXP is unavailable")):
            self.game.play_square((0, 0))
            self.click("history-0")
            self.click("retry-trial")
            self.assertIs(self.game.session, trial)
            self.assertEqual(trial.displayed.sequence, 0)
            self.assertIs(trial.phase, MatchPhase.FINISHED)
            self.assertTrue(self.game.can_restore_draft)
        self.click("retry-trial")
        self.assertEqual(self.game.session.trial_parent.match_id, trial.match_id)
        self.assertEqual(self.game.session.trial_parent.sequence, 0)
        self.assertEqual(self.game.ledger.total, trial.reward.exp)

    def test_edited_position_opens_independent_terminal_or_playable_study(self):
        self.click("review")
        self.click("study-new")
        source = self.game.study
        snapshot = source.nodes, source.metadata, source.selected_node
        for text in ("B###\n####\n####\n####", "....\n.WB.\n.BW.\n...."):
            self.click("research-edit")
            draft = self.game.editor.draft
            position = parse_legacy_board(text, side_to_move=Cell.WHITE, victory=Victory.LEAST)
            draft.edit_displayed(position)
            self.click("new-study")
            child = self.game.study
            self.assertNotEqual(child.document_id, source.document_id)
            self.assertIsNone(child.source_match_id)
            self.assertEqual(child.initial_position, position)
            self.assertEqual(child.metadata, source.metadata)
            self.assertEqual(child.selected_node.result is not None, not bool(legal_moves(position)))
            self.click("return-edited-study")
            self.assertIs(self.game.study, source)
            self.assertEqual((source.nodes, source.metadata, source.selected_node), snapshot)

    def test_dungeon_diagnostics_show_failure_retries_and_save_a_successful_fallback(self):
        from reversi_ex.domain import initial_position

        dungeon = self.enterContext(patch("reversi_ex.presentation.game.DungeonRuntime"))()
        self.game.dungeon = dungeon
        self.click("new")
        self.click("mode-dungeon")
        self.click("human-2")
        with patch("reversi_ex.presentation.game.randbits", return_value=5486):
            self.click("confirm-setup")
        request, = dungeon.submit.call_args.args
        name = "geo-fixed-labyrinth"
        attempts = tuple(DungeonAttempt(seed, name, name, (40, 40), (19, 19), (), 9, ("No legal opening",), False)
                         for seed in range(5486, 5494))
        failure = DungeonProvenance(5486, "fixture-v1", "mulberry32-v1", attempts, DungeonFailureReason.NO_PLAYABLE_OPENING)
        dungeon.poll.return_value = DungeonReply(request, error="No playable opening", provenance=failure)
        self.game.update(1)
        self.assertEqual(self.game.dungeon_trace, failure)
        self.click("dungeon-setup-details")
        for _ in range(7):
            self.click("dungeon-details-next")
        with patch.object(self.game.skin, "text", wraps=self.game.skin.text) as draw_text:
            self.draw()
        self.assertTrue(any("5493" in call.args[1] for call in draw_text.call_args_list))
        self.key(pygame.K_ESCAPE)

        with patch("reversi_ex.presentation.game.randbits", return_value=2897):
            self.click("confirm-setup")
        request, = dungeon.submit.call_args.args
        position = initial_position(Mode.NORMAL, request.width, request.height)
        attempt = DungeonAttempt(2897, "axis-gallery", "field", (17, 13), (7, 5), (), 17, ("fixture failure",), True)
        trace = DungeonProvenance(2897, "fixture-v1", "mulberry32-v1", (attempt,))
        dungeon.poll.return_value = DungeonReply(
            request, position, DungeonSource(2897, "axis-gallery", "fixture-v1"), provenance=trace,
        )
        self.game.update(2)
        self.assertEqual(self.game.dungeon_trace, trace)
        self.click("dungeon-match-details")
        with patch.object(self.game.skin, "text", wraps=self.game.skin.text) as draw_text:
            self.draw()
        self.assertTrue(any("axis-gallery" in call.args[1] and "field" in call.args[1] for call in draw_text.call_args_list))
        self.key(pygame.K_ESCAPE)
        self.click("save")
        self.assertEqual(load_match(self.directory / "match.json").dungeon_source.provenance, trace)

    def test_study_pv_draws_current_move_turn_and_terminal_result(self):
        session = GameSession.start(parse_legacy_board("....\n.WB.\n.BW.\n...."),
                                    settings=MatchSettings(white=None), animate=False)
        for square in ((2, 3), (3, 3), (3, 2), (1, 3), (0, 3), (3, 1), (3, 0)):
            session.submit_move(square)
        study = StudyDocument.from_match(session)
        self.game._open_study(study)
        line = ((0, 1), (1, 0))
        study.preview_line(line)
        self.assertIs(self.game.active_color, Cell.WHITE)
        self.assertEqual(self.game.display.last, line[0])
        self.assertTrue(study.advance_preview())
        self.assertEqual(self.game.preview, line[0])
        self.assertEqual(self.game.display.position, study.preview_node.position)
        self.assertIs(self.game.display.result.winner, Cell.WHITE)
        self.assertIsNone(self.game.active_color)
        self.assertEqual(self.game.display.last, line[1])
        self.assertIsNone(study.selected_node.result)
        with patch.object(self.game.skin, "text", wraps=self.game.skin.text) as draw_text:
            self.draw()
        labels = {call.args[1] for call in draw_text.call_args_list}
        self.assertIn("候補 A2 をプレビュー中 · 終局 · 白の勝ち · 最終着手 B1", labels)

    def test_dungeon_process_cancel_generated_start_and_same_board_rematch(self):
        dungeon = DungeonRuntime()
        self.addCleanup(dungeon.wait_closed)
        self.addCleanup(dungeon.close)
        self.game.dungeon = dungeon
        original = self.game.session
        self.click("editor-tab")
        draft = self.game.editor.draft
        self.click("stamp")
        previous_draft = draft.state
        self.click("exit")
        self.assertTrue(original.can_move)
        self.click("new")
        self.click("mode-dungeon")
        self.click("confirm-setup")
        self.assertTrue(self.game.generating)
        self.click("profile-2")
        self.assertFalse(self.game.generating)
        self.assertIs(self.game.session, original)
        self.click("close-picker")
        self.click("confirm-setup")
        self.assertTrue(self.game.generating)
        self.click("close-setup")
        self.assertFalse(self.game.generating)
        self.assertIs(self.game.session, original)
        self.assertIs(original.phase, MatchPhase.ACTIVE)
        self.click("new")
        self.click("width-inc")
        self.click("victory-least")
        self.click("human-2")
        with patch("reversi_ex.presentation.game.randbits", return_value=42):
            self.click("confirm-setup")
        self.wait_for(lambda: not self.game.generating)
        self.assertIsNone(self.game.settings, self.game.notice)
        game = self.game.session
        self.assertIs(game.mode, Mode.DUNGEON)
        self.assertEqual(game.dungeon_source.seed, 42)
        position = game.initial_position
        self.assertEqual((position.topology.width, position.topology.height, position.victory),
                         (17, 16, Victory.LEAST))
        self.assertTrue(legal_moves(position))
        self.game.rematch()
        self.assertNotEqual(game.match_id, self.game.session.match_id)
        self.assertEqual(position, self.game.session.initial_position)
        self.assertEqual(game.dungeon_source, self.game.session.dungeon_source)
        with patch("reversi_ex.presentation.game.randbits", return_value=42):
            self.click("regenerate")
        self.wait_for(lambda: not self.game.generating)
        self.assertIsNone(self.game.settings, self.game.notice)
        self.assertEqual(self.game.session.dungeon_source.seed, 43)
        source = self.game.session.dungeon_source
        generated = self.game.display.position
        self.click("edit-position")
        self.assertEqual(draft.position, generated)
        self.assertEqual((draft.state.generation.generator_id, draft.state.generation.version,
                          draft.state.generation.seed), (source.generator_id, source.generator_version, 43))
        self.click("undo")
        self.assertEqual(draft.state, previous_draft)

    def test_research_starts_from_visible_preview_without_using_study_ai_as_a_seat(self):
        self.click("new")
        self.click("mode-corner_walls")
        self.click("human-2")
        self.click("confirm-setup")
        original = self.game.session
        initial = original.latest.position
        self.click_at(self.game.geometry.bounds(legal_moves(initial)[0].coordinate).center)
        self.key(pygame.K_SPACE)
        self.click("review")
        self.click("study-new")
        self.assertTrue(self.game.in_study)
        study = self.game.study
        source = study.selected_node
        history = original.history
        preview_move = legal_moves(source.position)[0].coordinate
        self.click_at(self.game.geometry.bounds(preview_move).center)
        preview = self.game.display.position
        self.assertNotEqual(preview, source.position)
        self.click("research-play")
        game = self.game.session
        self.assertEqual(original.history, history)
        self.assertNotEqual(game.match_id, original.match_id)
        self.assertIs(game.mode, Mode.CORNER_WALLS)
        self.assertEqual(game.initial_position, preview)
        self.assertEqual(game.study_source.document_id, study.document_id)
        self.assertEqual(game.study_source.node_id, source.node_id)
        self.assertEqual(game.study_source.preview_move, preview_move)
        self.assertIsNone(game.settings.black)
        self.assertIsNone(game.settings.white)
        self.assertFalse(game.settings.analysis.visible)
        self.assertIsNone(game.reward)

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
