"""Home navigation and settings through the desktop application's entry points."""

import ctypes
import os
import subprocess
import sys
import unittest
from ctypes import wintypes
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch

import pygame

from reversi_ex.ai.profiles import EX_EXPERIMENTAL_VERSION, DifficultyId, EngineId, resolve_profile
from reversi_ex.ai.runtime import SearchRuntime
from reversi_ex.application.game import GameSession, MatchPhase
from reversi_ex.domain import Mode, Victory, initial_position
from reversi_ex.editor import BoardDraft
from reversi_ex.presentation.camera import BoardGeometry
from reversi_ex.presentation.editor_fields import position_text_input
from reversi_ex.presentation.game import GameUI, draw_game, run_game
from reversi_ex.presentation.help_view import HELP_TOPICS, draw_help
from reversi_ex.presentation.library_view import HomeLibrary
from reversi_ex.presentation.widgets import CANVAS_SIZE, Skin, Viewport, _wrap
from reversi_ex.presentation.workspace_layout import toolbar_controls, workspace_layout
from reversi_ex.storage.board_records import BoardLibrary
from reversi_ex.storage.legacy_board import parse_legacy_board
from reversi_ex.storage.match_records import load_match, match_record_path, save_match, save_match_by_id
from reversi_ex.storage.study_records import StudyLibrary
from reversi_ex.storage.view_preferences import MotionMode, load_view_preferences
from reversi_ex.study import StudyDocument, StudyMetadata
from tests.pygame_support import init_dummy_display
from tests.test_runtime_windows import post, visible_windows


class HomeUITests(unittest.TestCase):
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
        self.addCleanup(self.runtime.wait_closed)
        self.addCleanup(self.runtime.close)
        self.game = GameUI(self.runtime, self.directory, start_home=True)
        self.canvas = pygame.Surface(CANVAS_SIZE)
        self.viewport = Viewport.fit(CANVAS_SIZE)

    def buttons(self):
        draw_game(self.canvas, self.game, (-1, -1), 0)
        return {button.key: button.rect.center for button in self.game.skin.buttons}

    def click(self, key):
        point = self.buttons()[key]
        for kind in (pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP):
            self.game.handle(pygame.event.Event(kind, pos=point, button=1), self.viewport)

    def key(self, key):
        self.game.handle(pygame.event.Event(pygame.KEYDOWN, key=key, mod=0), self.viewport)

    def test_about_shows_current_version_and_has_modal_focus(self):
        from reversi_ex import __version__

        self.click("home-about")
        with patch.object(self.game.skin, "text", wraps=self.game.skin.text) as draw_text:
            self.assertEqual(set(self.buttons()), {"home-about-close"})
        self.assertIn(f"バージョン {__version__}", [call.args[1] for call in draw_text.call_args_list])
        self.key(pygame.K_ESCAPE)
        self.assertIn("home-play", self.buttons())

    def test_first_launch_routes_to_play_study_editor_and_help(self):
        self.assertTrue(self.game.in_home)
        self.assertNotIn("home-continue", self.buttons())
        self.click("home-help")
        self.assertEqual(set(self.buttons()), {"home-help-close", *[f"help-topic-{key}" for key in HELP_TOPICS]})
        self.assertEqual(self.game.home_help_topic, "start")
        self.click("help-topic-modes")
        self.assertEqual(self.game.home_help_topic, "modes")
        self.buttons()
        self.key(pygame.K_TAB)
        self.key(pygame.K_TAB)
        self.key(pygame.K_RETURN)
        self.assertEqual(self.game.home_help_topic, "start")
        self.key(pygame.K_ESCAPE)
        self.assertIsNone(self.game.home_help_topic)
        self.click("home-play")
        self.assertEqual((self.game.setup.width, self.game.setup.height), (8, 8))
        self.assertEqual(self.game.settings.choices.white.profile.difficulty_id.value, "normal")
        self.click("close-setup")
        self.assertTrue(self.game.in_home)
        self.assertNotIn("home-current", self.buttons())

        self.click("home-editor")
        self.assertTrue(self.game.in_editor)
        self.assertIs(self.game.editor.skin, self.game.skin)
        self.click("exit")
        self.assertTrue(self.game.in_home)
        self.click("home-study")
        self.assertTrue(self.game.in_study)
        self.assertIsNone(self.game.study.source_match_id)
        self.click("research-help")
        self.assertTrue(self.game.research.modal_open)
        self.assertEqual(self.game.research._help_topic, "research")
        self.key(pygame.K_ESCAPE)
        self.assertTrue(self.game.in_study)
        self.assertFalse(self.game.research.modal_open)
        self.click("match-tab")
        self.assertTrue(self.game.in_home)

    def test_help_text_fits_in_both_languages_at_maximum_text_size(self):
        surface = pygame.Surface((1100, 800))
        for language in ("ja", "en"):
            skin = Skin(language=language, text_scale=1.5)
            for key, (_, paragraphs) in HELP_TOPICS.items():
                with self.subTest(language=language, topic=key):
                    skin.begin((-1, -1))
                    with (patch.object(skin, "paragraph", wraps=skin.paragraph) as draw_paragraph,
                          patch.object(skin, "text", wraps=skin.text) as draw_text):
                        draw_help(surface, skin, key, lambda _: None, lambda: None)
                    captions = {call.args[1] for call in draw_text.call_args_list if call.kwargs.get("align") == "midtop"}
                    self.assertTrue({skin.language(*label) for label, _ in HELP_TOPICS.values()} <= captions, captions)
                    self.assertEqual(draw_paragraph.call_count, len(paragraphs))
                    for call in draw_paragraph.call_args_list:
                        _, message, rect = call.args
                        font = skin.font(call.kwargs["size"], False)
                        lines = _wrap(font, message, rect.width, rect.height // (font.get_linesize() + 1))
                        self.assertTrue(lines, message)
                        self.assertFalse(lines[-1].endswith("…"), message)

    def test_app_startup_checks_native_files_without_probing_or_launching_a_child(self):
        self.addCleanup(self.setUpClass)
        with (patch("reversi_ex.presentation.game.check_native_installation", return_value=None) as check,
              patch("reversi_ex.ai.native._start_bridge") as start,
              patch("reversi_ex.ai.native.select_native_bridge") as select,
              patch("reversi_ex.presentation.game.data_directory", return_value=self.directory),
              patch("pygame.event.get", return_value=[pygame.event.Event(pygame.QUIT)])):
            self.assertEqual(run_game(), 0)
        check.assert_called_once_with()
        start.assert_not_called()
        select.assert_not_called()

    def test_quick_play_and_experimental_profile_save_and_study_selection(self):
        self.click("home-quick")
        self.assertIs(self.game.session.mode, Mode.NORMAL)
        self.assertEqual(self.game.session.settings.white.profile, resolve_profile(EngineId.EX, DifficultyId.NORMAL))
        self.click("new")
        self.click("profile-2")
        self.click("difficulty-very_hard")
        self.assertNotIn("ex-experiment", self.buttons())
        self.click("picker-details")
        self.click("ex-experiment")
        self.click("choose-profile")
        self.click("confirm-setup")
        chosen = self.game.session.settings.white.profile
        self.assertEqual((chosen.engine_version, chosen.budget_ms), (EX_EXPERIMENTAL_VERSION, 2400))
        self.click("save")

        self.game = GameUI(self.runtime, self.directory, start_home=True)
        self.click("home-continue")
        self.assertEqual(self.game.session.settings.white.profile, chosen)
        self.click("home")
        self.click("home-study")
        self.click("research-difficulty")
        self.click("research-picker-engine-ex")
        self.click("research-picker-difficulty-master")
        self.assertNotIn("research-picker-ex-experiment", self.buttons())
        self.click("research-picker-ex-details")
        self.click("research-picker-ex-experiment")
        self.click("research-profile-close")
        research = self.game.study.analysis_profile
        self.assertEqual((research.engine_version, research.budget_ms), (EX_EXPERIMENTAL_VERSION, 6000))
        self.assertEqual(self.game.session.settings.white.profile, chosen)

    def test_saved_game_continues_and_can_open_as_a_study(self):
        self.click("home-play")
        self.click("human-2")
        self.click("confirm-setup")
        match = self.game.session
        self.game.play_square((3, 2))
        self.click("save")
        self.click("home")
        self.assertIs(match.phase, MatchPhase.PAUSED)
        self.assertIsNone(match.animation_token)
        self.click("home-current")
        self.assertIs(self.game.session, match)
        self.click("home")
        self.click("home-records")
        self.click("home-record-current")
        self.assertEqual(self.game.study.source_match_id, match.match_id)
        self.assertEqual(self.game.study.displayed_position, match.displayed.position)
        self.assertIs(self.game.session, match)
        self.click("save")
        document_id = self.game.study.document_id

        self.game = GameUI(self.runtime, self.directory, start_home=True)
        self.click("home-records")
        self.click(f"home-record-study-{document_id}")
        self.assertEqual(self.game.study.document_id, document_id)
        self.click("home")
        self.click("home-continue")
        self.assertEqual(self.game.session.match_id, match.match_id)
        self.assertEqual(self.game.session.history, match.history)

    def test_library_filters_metadata_and_previews_exports_and_deletes_a_board(self):
        boards = BoardLibrary(self.directory / "boards")
        position = initial_position(Mode.NORMAL, 7, 9, victory=Victory.LEAST)
        board = boards.save("壁つき盤面", BoardDraft(position).state)
        studies = StudyLibrary(self.directory)
        study = StudyDocument(initial_position(), mode=Mode.NORMAL, name="ＡＢＣ大会",
                              metadata=StudyMetadata(tags=("重点",), memo="次回に再検討"))
        studies.save(study)
        self.game.skin.text_scale = 1.5
        self.game.skin.language_id = "en"
        self.click("home-records")
        self.click("home-library-search")
        self.game.handle(pygame.event.Event(pygame.TEXTINPUT, text="abc 重点 再検討"), self.viewport)
        self.key(pygame.K_RETURN)
        self.assertIn(f"home-record-study-{study.document_id}", self.buttons())
        self.assertNotIn(f"home-record-board-{board.record_id}", self.buttons())
        self.click("home-library-clear")
        self.click("home-library-board")
        self.click("home-library-filters")
        self.click("home-library-mode-normal")
        self.assertNotIn(f"home-record-board-{board.record_id}", self.buttons())
        self.click("home-library-mode-sandbox")
        self.click("home-library-rule-least")
        self.click(f"home-library-preview-board-{board.record_id}")
        self.click("home-library-export")
        [export] = (self.directory / "exports").glob("library-board-*.txt")
        self.assertEqual(parse_legacy_board(export.read_text(), victory=Victory.LEAST), position)
        self.click("home-library-remove")
        self.assertEqual(set(self.buttons()), {"home-library-delete-confirm", "home-library-delete-cancel"})
        self.key(pygame.K_ESCAPE)
        self.assertEqual(boards.load(board.record_id), board)
        keys = self.buttons()
        self.assertEqual(len(keys), len(self.game.skin.buttons))
        self.assertIn("home-library-study-board", keys)
        self.game.skin.focus = "home-library-study-board"
        self.key(pygame.K_RETURN)
        self.assertEqual(self.game.study.initial_position, position)
        self.assertEqual(self.game.study.name, board.name)
        self.click("home")
        self.click("home-records")
        self.click(f"home-library-preview-board-{board.record_id}")
        self.click("home-library-remove")
        self.click("home-library-delete-confirm")
        self.assertNotIn(f"home-record-board-{board.record_id}", self.buttons())
        self.assertEqual(studies.load(study.document_id).name, study.name)

    def test_library_rematch_preserves_the_saved_match(self):
        self.click("home-play")
        self.click("human-2")
        self.click("confirm-setup")
        original = self.game.session
        self.game.play_square((3, 2))
        self.click("save")
        self.click("home")
        self.click("home-records")
        self.click("home-library-preview-current")
        self.click("home-library-rematch")
        self.assertIsNone(self.game.home_records)
        self.assertFalse(self.game.in_home)
        self.assertNotEqual(self.game.session.match_id, original.match_id)
        self.assertEqual(self.game.session.initial_position, original.initial_position)
        self.assertEqual(self.game.session.events, ())
        archive = match_record_path(self.directory, original.match_id)
        self.assertEqual(load_match(archive).history, original.history)

    def test_library_archive_removal_preserves_the_study_source_and_final_reward(self):
        source = GameSession.start(
            parse_legacy_board(".WB#\n####\n####\n####"), mode=Mode.SANDBOX, animate=False,
        )
        source.submit_move((0, 0))
        self.assertGreater(source.reward.exp, 0)
        save_match_by_id(self.directory, source, ledger=self.game.ledger, settle=True)
        archive = match_record_path(self.directory, source.match_id)
        study = StudyDocument.from_match(source)
        StudyLibrary(self.directory).save(study)
        initial_bytes = archive.read_bytes(), (self.directory / "exp.json").read_bytes()
        self.game.skin.language_id = "en"
        self.game.skin.text_scale = 1.5
        self.click("home-records")
        self.click("home-library-match")
        self.click(f"home-library-preview-{archive.stem}")
        self.click("home-library-remove")
        self.key(pygame.K_ESCAPE)
        self.assertIn(f"home-record-{archive.stem}", self.buttons())
        self.click("home-library-remove")
        self.click("home-library-delete-confirm")
        self.assertNotIn(f"home-record-{archive.stem}", self.buttons())
        self.assertEqual((archive.read_bytes(), (self.directory / "exp.json").read_bytes()), initial_bytes)

        cold = GameUI(self.runtime, self.directory, start_home=True)
        self.game = cold
        self.click("home-records")
        self.assertNotIn(f"home-record-{archive.stem}", self.buttons())
        self.click("home-library-trash")
        self.click(f"home-library-preview-{archive.stem}")
        entry = self.game.home_records._selected
        self.assertEqual((entry.mode, entry.victory, entry.size), (Mode.SANDBOX, Victory.MOST, (4, 4)))
        self.assertEqual((entry.saved_at_ns, entry.size_bytes), (archive.stat().st_mtime_ns, len(initial_bytes[0])))
        self.assertEqual(self.game.home_records._trash_bytes, entry.size_bytes)
        self.click("home-library-restore")
        self.assertEqual(self.game.home_records._trash_bytes, 0)
        self.assertNotIn(f"home-library-preview-{archive.stem}", self.buttons())
        self.click("home-library-all")
        self.assertIn(f"home-record-{archive.stem}", self.buttons())
        self.assertEqual((archive.read_bytes(), (self.directory / "exp.json").read_bytes()), initial_bytes)
        self.click(f"home-record-study-{study.document_id}")
        self.click("research-return-source")
        self.assertEqual(cold.session.history, source.history)
        self.assertEqual(cold.ledger.total, source.reward.exp)

    def test_library_reading_large_catalog_leaves_filters_and_close_available(self):
        archive = match_record_path(self.directory, "large-library-match")
        save_match(archive, GameSession.start(match_id="large-library-match"))
        for index in range(50):
            (archive.parent / f"bad-{index}.json").write_text("{", encoding="utf-8")
        entered, release = Event(), Event()
        original = HomeLibrary._read_catalog

        def delayed_scan(library, cancelled=None):
            entered.set()
            release.wait(2)
            return original(library, cancelled)

        with patch.object(HomeLibrary, "_read_catalog", delayed_scan):
            try:
                self.click("home-records")
                self.assertTrue(entered.wait(0.5))
                self.assertNotIn(f"home-record-{archive.stem}", self.buttons())
                self.click("home-library-filters")
                self.assertIn("home-library-mode-normal", self.buttons())
                release.set()
                deadline = monotonic() + 2
                while f"home-record-{archive.stem}" not in self.buttons() and monotonic() < deadline:
                    sleep(0.01)
                self.assertIn(f"home-record-{archive.stem}", self.buttons())
                self.click("home-records-close")
                self.assertIsNone(self.game.home_records)
            finally:
                release.set()

    def test_match_analysis_selection_survives_home_restart_and_mode_changes(self):
        self.click("home-play")
        self.click("human-2")
        self.click("confirm-setup")
        self.click("analysis-visibility")
        self.click("analysis-profile")
        self.click("engine-egaroucid")
        self.click("difficulty-easy")
        self.click("choose-profile")
        expected = resolve_profile(EngineId.EGAROUCID, DifficultyId.EASY)
        self.assertEqual(self.game.analysis_config.profile, expected)
        self.click("new")
        self.assertEqual(self.game.settings.choices.analysis.profile, expected)

        # Reopen from disk without saving the live match or closing its setup.
        self.game = GameUI(self.runtime, self.directory, start_home=True)
        self.click("home-play")
        for mode in ("corner_walls", "normal"):
            self.click(f"mode-{mode}")
            self.assertEqual(self.game.settings.choices.analysis.profile, expected)
        self.click("confirm-setup")
        self.assertEqual(self.game.analysis_config.profile, expected)
        self.assertFalse(self.game.analysis_config.visible)
        self.assertIsNone(self.game.session.settings.white)

    def test_shared_preferences_restore_and_affect_only_the_intended_paths(self):
        self.click("home-preferences")
        self.click("pref-language-en")
        self.click("pref-text_scale-150")
        self.click("pref-motion-none")
        self.click("pref-volume-down")
        self.click("preferences-controls")
        self.click("pref-show_match_analysis-1")
        self.click("pref-show_study_analysis-0")
        self.click("pref-legal-N")
        self.click("pref-history-1")
        self.click("preferences-close")
        self.game = GameUI(self.runtime, self.directory, start_home=True)
        self.assertEqual(self.game.skin.language("日本語", "English"), "English")
        self.assertEqual(self.game.skin.text_scale, 1.5)
        self.assertEqual(self.game.preferences.volume, .45)
        self.assertIs(self.game.preferences.motion, MotionMode.NONE)
        self.click("home-play")
        self.click("human-2")
        self.click("confirm-setup")
        self.assertTrue(self.game.analysis_config.visible)
        self.key(pygame.K_l)
        self.assertIsNone(self.game.skin.focus)
        self.key(pygame.K_n)
        self.assertEqual(self.game.skin.focus, "board")
        self.key(pygame.K_RETURN)
        self.assertEqual(self.game.session.latest.sequence, 1)
        self.assertIsNone(self.game.session.animation_token)
        self.key(pygame.K_PAGEUP)
        self.assertEqual(self.game.session.displayed.sequence, 0)
        self.key(pygame.K_PAGEDOWN)
        self.assertEqual(self.game.session.displayed.sequence, 1)
        events = self.game.session.events
        self.click("pause")
        self.click("pause-preferences")
        self.click("pref-motion-fast")
        self.click("preferences-close")
        self.assertTrue(self.game.paused)
        self.assertEqual(self.game.session.events, events)
        self.click("study-tab")
        self.assertFalse(self.game.analysis_config.visible)
        self.assertIs(load_view_preferences(self.game.preferences_path).motion, MotionMode.FAST)

    def test_editor_and_study_refresh_language_and_ime_uses_window_coordinates(self):
        def rendered_labels():
            with patch.object(self.game.skin, "text", wraps=self.game.skin.text) as draw_text:
                self.buttons()
            return {call.args[1] for call in draw_text.call_args_list}

        self.click("home-editor")
        self.assertIn("盤面作成", rendered_labels())
        self.click("exit")
        self.click("home-preferences")
        self.click("pref-language-en")
        self.click("preferences-close")
        self.click("home-editor")
        self.assertIn("Board editor", rendered_labels())
        self.click("exit")
        self.click("home-study")
        self.assertIn("Library", rendered_labels())
        self.click("preferences")
        self.click("pref-language-ja")
        self.click("preferences-close")
        self.assertIn("研究一覧", rendered_labels())

        viewport = Viewport.fit((2048, 1440), window_size=(1024, 720))
        self.assertEqual(viewport.rect, pygame.Rect(0, 80, 2048, 1280))
        with patch("pygame.key.set_text_input_rect") as set_input_rect:
            position_text_input(pygame.Rect(400, 200, 200, 30), viewport)
        set_input_rect.assert_called_once_with(pygame.Rect(320, 200, 160, 24))

    def test_dpi_ratios_map_letterboxed_mouse_input_to_the_same_logical_point(self):
        for ratio in (1, 1.25, 1.5, 2):
            with self.subTest(ratio=ratio):
                drawable = (round(1024 * ratio), round(720 * ratio))
                viewport = Viewport.fit(drawable, window_size=(1024, 720))
                self.assertEqual(viewport.logical((512, 360)), (640, 400))
                self.assertEqual(viewport.logical((320, 200)), (400, 200))
                self.assertLess(viewport.logical((512, 20))[1], 0)


@unittest.skipUnless(sys.platform == "win32" and os.environ.get("REVERSI_EX_SMOKE") == "source",
                     "opt-in real Windows application smoke")
class WindowsHomeSmoke(unittest.TestCase):
    def test_source_home_settings_and_resized_match(self):
        repository = Path(__file__).resolve().parents[1]
        root = Path(self.enterContext(TemporaryDirectory()))
        data = root / "ReversiEX"
        env = os.environ.copy()
        env.pop("SDL_VIDEODRIVER", None)
        env.update(PYTHONPATH=str(repository / "src"), LOCALAPPDATA=str(root))
        pid_file = root / "ui-pid.txt"
        # The Windows venv launcher can have a different PID from the Python process with the SDL window.
        launcher = (
            "import os, runpy, sys; from pathlib import Path; "
            "Path(sys.argv.pop(1)).write_text(str(os.getpid()), encoding='ascii'); "
            "runpy.run_module('reversi_ex', run_name='__main__', alter_sys=True)"
        )
        process = subprocess.Popen([sys.executable, "-c", launcher, str(pid_file)], cwd=repository, env=env)
        self.addCleanup(self.stop_process, process, pid_file)
        self.wait_for(pid_file.is_file)
        ui_pid = int(pid_file.read_text(encoding="ascii"))
        window, *_ = self.wait_for(lambda: visible_windows(ui_pid))
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetClientRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
        user32.SetWindowPos.argtypes = (wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                       ctypes.c_int, ctypes.c_int, wintypes.UINT)

        def client_size():
            rect = wintypes.RECT()
            self.assertTrue(user32.GetClientRect(window, ctypes.byref(rect)))
            return rect.right, rect.bottom

        def click(x, y):
            viewport = Viewport.responsive(client_size())
            x, y = viewport.window_bounds(pygame.Rect(x, y, 1, 1)).topleft
            location = x | y << 16
            post(window, 0x0200, 0, location)
            post(window, 0x0201, 1, location)
            post(window, 0x0202, 0, location)

        click(505, 695)  # Home settings
        click(939, 410)  # Motion off
        prefs = data / "view-preferences.json"
        self.wait_for(prefs.is_file)
        self.assertIs(load_view_preferences(prefs).motion, MotionMode.NONE)
        click(941, 147)  # Close settings
        click(314, 202)  # Play a match
        click(886, 459)  # White human
        click(930, 665)  # Start match
        self.wait_for((data / "mode-setups.json").is_file)

        self.assertTrue(user32.SetWindowPos(window, None, 0, 0, 1052, 758, 0x0016))
        self.wait_for(lambda: client_size()[0] < 1120)
        sleep(.2)
        canvas_size = Viewport.responsive(client_size()).canvas_size
        layout = workspace_layout(canvas_size, compact=True, info_open=False, adaptive=True)
        geometry = BoardGeometry.fit(initial_position().topology, layout.board)
        click(*geometry.bounds((3, 2)).center)
        click(*toolbar_controls(canvas_size[0])[5].center)  # Save match
        match_path = data / "match.json"
        self.wait_for(match_path.is_file)
        match = load_match(match_path)
        self.assertIsNone(match.settings.white)
        self.assertEqual(match.latest.last_move.move.coordinate, (3, 2))
        post(window, 0x0010)
        self.assertEqual(process.wait(timeout=12), 0)

    def wait_for(self, condition):
        deadline = monotonic() + 10
        while monotonic() < deadline:
            if result := condition():
                return result
            sleep(.05)
        self.fail(f"The application did not reach the expected state ({condition}).")

    @staticmethod
    def stop_process(process, pid_file):
        if process.poll() is None and pid_file.is_file():
            ui_pid = int(pid_file.read_text(encoding="ascii"))
            for window in visible_windows(ui_pid):
                post(window, 0x0010)
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)
