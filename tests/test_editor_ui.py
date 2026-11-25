"""Exercise the sandbox screen through Pygame and the game application API."""

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pygame

from reversi_ex.application.configuration import MatchSettings
from reversi_ex.application.game import GameSession
from reversi_ex.domain import Cell, Mode, legal_moves
from reversi_ex.editor import BoardDraft
from reversi_ex.presentation.editor import EditorScreen, copy_board_text
from reversi_ex.presentation.widgets import CANVAS_SIZE, Skin, Viewport
from reversi_ex.storage.board_records import BoardLibrary
from reversi_ex.storage.legacy_board import parse_legacy_board, serialize_legacy_board
from tests.pygame_support import init_dummy_display


class EditorScreenTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.environ.get("REVERSI_EDITOR_NATIVE_VIDEO") or os.environ.get("REVERSI_RX07_NATIVE_VIDEO"):
            pygame.display.init()
        else:
            init_dummy_display()
        pygame.font.init()
        pygame.display.set_mode((1024, 720))

    @classmethod
    def tearDownClass(cls):
        pygame.quit()

    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.library = BoardLibrary(self.directory / "boards")
        self.draft = BoardDraft()
        self.game = None
        self.exits = 0
        self.screen = EditorScreen(self.draft, self.library, on_trial=self.start_trial, on_exit=self.exit_editor)
        self.canvas = pygame.Surface(CANVAS_SIZE)
        self.display = pygame.display.get_surface()
        self.viewport = Viewport.fit(self.display.size)

    def start_trial(self, trial):
        self.game = GameSession.start(trial.position, mode=Mode.SANDBOX,
                                     settings=MatchSettings(black=None, white=None), animate=False)

    def exit_editor(self):
        self.exits += 1

    def draw(self):
        self.screen.draw(self.canvas)
        self.display.blit(pygame.transform.scale(self.canvas, self.viewport.rect.size), self.viewport.rect)
        pygame.display.flip()

    def send(self, kind, **data):
        if "pos" in data:
            x, y = data["pos"]
            rect = self.viewport.rect
            data["pos"] = (rect.x + x * rect.width // CANVAS_SIZE[0], rect.y + y * rect.height // CANVAS_SIZE[1])
        return self.screen.handle_event(pygame.event.Event(kind, **data), self.viewport)

    def button(self, key):
        self.draw()
        buttons = {button.key: button for button in self.screen.skin.buttons}
        self.assertIn(key, buttons)
        point = buttons[key].rect.center
        self.assertTrue(self.send(pygame.MOUSEBUTTONDOWN, pos=point, button=1))
        self.send(pygame.MOUSEBUTTONUP, pos=point, button=1)

    def key(self, key, mod=0):
        self.assertTrue(self.send(pygame.KEYDOWN, key=key, mod=mod))

    def text(self, text):
        self.assertTrue(self.send(pygame.TEXTINPUT, text=text))

    def drag(self, start, end):
        geometry = self.screen.board.geometry
        start = geometry.bounds(start).center
        end = geometry.bounds(end).center
        self.assertTrue(self.send(pygame.MOUSEBUTTONDOWN, pos=start, button=1))
        self.send(pygame.MOUSEMOTION, pos=end, buttons=(1, 0, 0))
        self.send(pygame.MOUSEBUTTONUP, pos=end, button=1)

    def test_legacy_clipboard_trial_displayed_export_and_edit_then_undo(self):
        old_text = "x 0 _ -\r\n . w b .\r\n . b w .\r\n e . . .\r\n"
        pygame.scrap.put_text(old_text)
        self.button("editor-files")
        self.button("paste")
        self.assertEqual(self.draft.position, parse_legacy_board(old_text))
        pygame.scrap.put_text("bad board")
        self.button("paste")
        self.assertEqual(self.draft.position, parse_legacy_board(old_text))
        self.assertTrue(self.screen.notice)
        self.button("editor-tools")
        self.button("paint-wall")
        self.drag((3, 0), (3, 0))
        self.button("editor-board")
        self.button("player")
        draft_before_play = self.draft.state
        self.button("try")
        self.assertEqual(self.game.mode, Mode.SANDBOX)
        self.assertEqual(self.game.initial_position.side_to_move, Cell.WHITE)
        for _ in range(2):
            self.game.submit_move(legal_moves(self.game.latest.position)[0].coordinate)
        latest = self.game.latest
        past = self.game.show_sequence(1)
        self.assertNotEqual(past.position.stones, latest.position.stones)
        copy_board_text(self.game.displayed.position)
        clipboard = pygame.scrap.get_text()
        self.assertEqual(serialize_legacy_board(past.position), clipboard.replace("\r\n", "\n"))
        self.assertEqual(parse_legacy_board(clipboard).stones, past.position.stones)
        self.draft.edit_displayed(self.game.displayed.position)
        self.assertEqual(self.draft.position, past.position)
        self.assertIs(self.game.latest, latest)
        self.button("undo")
        self.assertIs(self.draft.state, draft_before_play)
        self.button("editor-files")
        self.button("copy")
        self.assertEqual(parse_legacy_board(pygame.scrap.get_text()).stones, draft_before_play.position.stones)

    def test_legacy_text_export_describes_metadata_loss_and_works_without_clipboard(self):
        self.button("stamp")
        self.button("editor-board")
        self.button("victory")
        position = self.draft.position
        self.button("editor-files")
        with patch("pygame.scrap.put_text", side_effect=pygame.error("Clipboard unavailable")) as copy:
            self.button("copy")
            self.assertIn("Clipboard unavailable", self.screen.notice)
            self.button("export")
            with patch.object(self.screen.skin, "paragraph", wraps=self.screen.skin.paragraph) as draw_text:
                self.draw()
            note = next(call.args[1] for call in draw_text.call_args_list if "生成seed" in call.args[1])
            for omitted in ("勝利条件", "担当色", "手番", "AI設定", "盤面名", "棋譜"):
                self.assertIn(omitted, note)
            self.button("dialog-confirm")
            copy.assert_called_once()
        path, = (self.directory / "exports").glob("ex-draft-*.txt")
        self.assertEqual(path.read_text(encoding="utf-8").strip(), serialize_legacy_board(position))
        self.assertIs(self.draft.position, position)

    def test_drawing_tools_confirmation_preview_and_one_stroke_undo(self):
        self.button("paint-wall")
        self.button("rectangle")
        self.drag((1, 1), (6, 6))
        self.button("paint-white")
        self.button("fill")
        self.drag((2, 2), (2, 2))
        self.assertEqual(self.draft.position.cell_at((5, 5)), Cell.WHITE)
        self.assertEqual(self.draft.position.cell_at((0, 0)), Cell.EMPTY)
        self.button("brush")
        self.button("paint-black")
        self.button("mirror-x")
        self.drag((0, 0), (0, 7))
        self.assertEqual(self.draft.position.cell_at((7, 5)), Cell.BLACK)
        self.button("undo")
        self.assertEqual(self.draft.position.cell_at((0, 4)), Cell.EMPTY)
        self.assertEqual(self.draft.position.cell_at((7, 5)), Cell.EMPTY)
        self.button("redo")
        self.button("paint-empty")
        self.button("line")
        self.drag((0, 2), (0, 5))
        self.assertEqual(self.draft.position.cell_at((0, 3)), Cell.EMPTY)
        self.button("stamp")
        self.assertEqual(self.draft.position.cell_at((4, 3)), Cell.BLACK)
        before_resize = self.draft.position
        self.button("editor-board")
        self.button("resize")
        self.text("5")
        self.key(pygame.K_TAB)
        self.text("7")
        self.button("dialog-confirm")
        self.assertIs(self.draft.position, before_resize)
        self.assertTrue(self.screen.notice)
        self.button("dialog-confirm")
        self.assertEqual((self.draft.position.topology.width, self.draft.position.topology.height), (5, 7))
        self.assertEqual(self.draft.position.cell_at((1, 5)), Cell.WALL)
        self.button("undo")
        self.assertIs(self.draft.position, before_resize)

    def test_named_board_ime_save_thumbnail_open_and_confirmed_delete(self):
        self.button("stamp")
        self.button("save")
        self.assertTrue(self.send(pygame.TEXTEDITING, text="どうくつ", start=0, length=4))
        self.key(pygame.K_RETURN)
        self.assertEqual(self.library.listing().records, ())
        self.text("洞窟盤面")
        self.key(pygame.K_z, pygame.KMOD_CTRL)
        self.key(pygame.K_RETURN)
        record, = self.library.listing().records
        self.assertEqual((record.name, record.state), ("洞窟盤面", self.draft.state))
        self.assertFalse(self.draft.dirty)
        self.button("editor-files")
        self.draw()
        bounds = next(button.rect for button in self.screen.skin.buttons if button.key == f"record-{record.record_id}")
        self.assertNotEqual(self.canvas.get_at((bounds.x + 40, bounds.centery)),
                            self.canvas.get_at((bounds.right - 8, bounds.centery)))

        self.drag((0, 0), (0, 0))
        self.assertTrue(self.draft.dirty)
        unsaved = self.draft.state
        self.button(f"record-{record.record_id}")
        self.button("load")
        self.button("dialog-cancel")
        self.assertIs(self.draft.state, unsaved)
        self.button("load")
        self.button("dialog-confirm")
        self.assertEqual(self.draft.state, record.state)
        self.button("undo")
        self.assertIs(self.draft.state, unsaved)
        self.button("redo")
        self.button("delete")
        self.button("dialog-cancel")
        self.assertEqual(self.library.listing().records, (record,))
        self.button("delete")
        self.button("dialog-confirm")
        self.assertEqual(self.library.listing().records, ())

    def test_workspace_tabs_keyboard_focus_and_clickable_overview(self):
        self.screen.skin.text_scale = 1.5
        self.button("editor-board")
        self.button("resize")
        self.draw()
        self.assertEqual(self.screen.skin.focus, "dialog-field-0")
        self.assertNotIn("exit", {button.key for button in self.screen.skin.buttons})
        self.key(pygame.K_ESCAPE)
        self.draw()
        self.assertEqual(self.screen.skin.focus, "resize")
        self.assertEqual(self.exits, 0)
        previous_width = self.screen.board.area.width
        self.button("editor-panel")
        self.draw()
        self.assertGreater(self.screen.board.area.width, previous_width)
        self.assertNotIn("resize", {button.key for button in self.screen.skin.buttons})
        self.button("editor-panel")
        self.button("resize")
        self.text("64")
        self.key(pygame.K_TAB)
        self.text("64")
        self.key(pygame.K_RETURN)

        self.draw()
        board = self.screen.board
        self.assertLess(board.geometry.tile, 24)
        minimap = board.camera.minimap_rect(board.minimap_area)
        point = minimap.right - 2, minimap.bottom - 2
        self.send(pygame.MOUSEBUTTONDOWN, pos=point, button=1)
        self.send(pygame.MOUSEBUTTONUP, pos=point, button=1)
        self.assertGreaterEqual(board.geometry.tile, 24)
        self.assertTrue(board.area.collidepoint(board.geometry.bounds((63, 63)).center))
        self.assertEqual(self.draft.position.cell_at((63, 63)), Cell.EMPTY)
        self.draw()
        self.screen.skin.focus = None
        self.key(pygame.K_TAB, pygame.KMOD_SHIFT)
        self.assertEqual(self.screen.skin.focus, "board")
        self.key(pygame.K_RIGHT)
        self.key(pygame.K_RETURN)
        self.assertEqual(self.draft.position.cell_at((33, 32)), Cell.BLACK)

    def test_overview_press_only_zooms_then_focus_loss_cancels_drag(self):
        self.draft.resize(64, 64)
        self.button("fit")
        self.drag((63, 63), (62, 63))
        self.assertEqual(self.draft.position.cell_at((63, 63)), Cell.EMPTY)
        self.assertGreaterEqual(self.screen.board.geometry.tile, 20)
        square = self.screen.board.geometry.bounds((63, 63)).center
        self.assertTrue(self.send(pygame.MOUSEBUTTONDOWN, pos=square, button=1))
        self.assertTrue(self.draft.painting)
        self.assertTrue(self.send(pygame.WINDOWFOCUSLOST))
        self.assertFalse(self.draft.painting)
        self.drag((63, 63), (62, 63))
        self.assertEqual(self.draft.position.cell_at((63, 63)), Cell.BLACK)
        self.assertEqual(self.draft.position.cell_at((62, 63)), Cell.BLACK)

    def test_fast_motion_outside_board_paints_through_the_visible_edge(self):
        geometry = self.screen.board.geometry
        start = geometry.bounds((2, 3)).center
        outside = geometry.rect.right + 18, start[1]
        self.assertTrue(self.send(pygame.MOUSEBUTTONDOWN, pos=start, button=1))
        self.send(pygame.MOUSEMOTION, pos=outside, buttons=(1, 0, 0))
        self.send(pygame.MOUSEBUTTONUP, pos=outside, button=1)
        self.assertTrue(all(self.draft.position.cell_at((x, 3)) is Cell.BLACK for x in range(2, 8)))
        self.button("undo")
        self.assertFalse(self.draft.can_undo)

    def test_keyboard_shortcuts_during_a_stroke_only_allow_escape(self):
        self.button("stamp")
        self.button("line")
        before = self.draft.state
        geometry = self.screen.board.geometry
        start, end = (geometry.bounds(square).center for square in ((0, 0), (4, 0)))
        self.send(pygame.MOUSEBUTTONDOWN, pos=start, button=1)
        self.send(pygame.MOUSEMOTION, pos=end, buttons=(1, 0, 0))
        for key, mods in ((pygame.K_z, pygame.KMOD_CTRL), (pygame.K_TAB, 0),
                          (pygame.K_RETURN, 0), (pygame.K_SPACE, 0)):
            self.key(key, mods)
            self.assertTrue(self.draft.painting)
            self.assertIsNone(self.screen.skin.focus)
        self.key(pygame.K_ESCAPE)
        self.send(pygame.MOUSEBUTTONUP, pos=end, button=1)
        self.assertIs(self.draft.state, before)
        self.assertEqual(self.exits, 0)
        self.key(pygame.K_z, pygame.KMOD_CTRL)
        self.assertIs(self.draft.position.cell_at((4, 3)), Cell.EMPTY)

    def test_bilingual_modal_focus_and_visible_ime_at_1024(self):
        for language, title in (("ja", "盤面作成"), ("en", "Board editor")):
            with self.subTest(language=language):
                self.screen.skin = Skin(language=language)
                with patch.object(self.screen.skin, "text", wraps=self.screen.skin.text) as draw_text:
                    self.button("save")
                    self.assertTrue(self.send(pygame.TEXTEDITING, text="研究盤", start=0, length=3))
                    self.draw()
                    labels = [call.args[1] for call in draw_text.call_args_list]
                    self.assertIn(title, labels)
                    self.assertIn("研究盤", labels)
                self.key(pygame.K_TAB)
                self.key(pygame.K_ESCAPE)
                self.key(pygame.K_RETURN)
                self.assertEqual(self.screen.skin.focus, "dialog-field-0")
                self.text(f"研究盤 {language}")
                self.key(pygame.K_TAB)
                self.assertEqual(self.screen.skin.focus, "dialog-confirm")
                self.key(pygame.K_RETURN)
        self.assertEqual({record.name for record in self.library.listing().records}, {"研究盤 ja", "研究盤 en"})

    def test_trial_rejection_and_callback_failure_leave_the_editor_usable(self):
        self.button("try")
        self.assertIsNone(self.game)
        self.assertTrue(self.screen.notice)
        self.assertFalse(self.draft.in_trial)
        self.button("stamp")
        unsaved = self.draft.state
        with patch.object(self.screen, "on_trial", side_effect=ValueError("Could not start trial")):
            self.button("try")
        self.assertFalse(self.draft.in_trial)
        self.assertIs(self.draft.state, unsaved)
        self.assertEqual(self.screen.notice, "Could not start trial")
        self.draw()
        play = next(button for button in self.screen.skin.buttons if button.key == "try")
        self.assertTrue(self.send(pygame.MOUSEBUTTONDOWN, pos=play.rect.center, button=1))
        self.assertFalse(self.draft.in_trial)
        self.assertTrue(self.send(pygame.MOUSEBUTTONUP, pos=play.rect.center, button=1))
        self.assertTrue(self.draft.in_trial)
        self.draft.return_to_draft()
        self.assertIs(self.draft.state, unsaved)
        self.assertTrue(self.draft.dirty)
        self.button("exit")
        self.assertEqual(self.exits, 1)
