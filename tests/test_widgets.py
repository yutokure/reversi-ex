"""Regression checks for the shared PyGame controls and modal focus."""

import unittest
from unittest.mock import patch

import pygame

from reversi_ex.presentation.widgets import Skin, dialog_panel, distribute, split_layout


class WidgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pygame.font.init()

    def setUp(self):
        self.surface = pygame.Surface((480, 300))
        self.skin = Skin(text_scale=1.5)
        self.actions = []

    def button(self, key, bounds, **kwargs):
        self.skin.button(self.surface, key, key, bounds, lambda: self.actions.append(key), **kwargs)

    def test_layout_uses_all_space_and_keeps_gaps(self):
        bounds = pygame.Rect(4, 10, 101, 58)
        first, rest = split_layout(bounds, 31)
        self.assertEqual(first, (4, 10, 31, 58))
        self.assertEqual(rest, (47, 10, 58, 58))
        rows = distribute(bounds, 3, gap=4, vertical=True)
        self.assertEqual([row.height for row in rows], [16, 17, 17])
        self.assertEqual([row.top for row in rows], [10, 30, 51])
        self.assertEqual(rows[-1].bottom, bounds.bottom)

    def test_narrow_labels_keep_requested_size_and_expose_the_full_label(self):
        label = "最終着手を表示 Show the last move"
        self.skin.begin((-1, -1))
        self.skin.focus = "last"
        button = pygame.Rect(20, 20, 106, self.skin.control_height())
        with patch.object(self.skin, "text", wraps=self.skin.text) as draw_text:
            self.skin.button(self.surface, "last", label, button, lambda: None, shortcut="End")
            self.assertTrue(draw_text.call_args.args[1].endswith("…"))
            self.assertEqual(draw_text.call_args.kwargs["size"], 17)
            self.skin.finish(self.surface)
        self.assertTrue(any("End" in call.args[1] for call in draw_text.call_args_list))

    def test_nested_modals_block_hidden_controls_and_restore_the_opener(self):
        def draw(level):
            self.skin.begin((-1, -1))
            self.button("open", (12, 12, 100, 40))
            if level >= 1:
                dialog_panel(self.surface, self.skin, (150, 0, 300, 160), identifier="outer")
                self.button("nested", (165, 12, 130, 40))
            if level >= 2:
                dialog_panel(self.surface, self.skin, (160, 80, 270, 160), identifier="inner")
                self.button("close", (175, 90, 130, 40))
            self.skin.finish(self.surface)

        draw(0)
        self.assertTrue(self.skin.click((30, 30)))
        draw(1)
        self.assertFalse(self.skin.click((30, 30)))
        self.skin.cycle_focus(False, board=True)
        self.assertEqual(self.skin.focus, "nested")
        self.assertTrue(self.skin.activate_focused())
        draw(2)
        self.assertFalse(self.skin.activate_focused())
        draw(1)
        self.assertEqual(self.skin.focus, "nested")
        draw(0)
        self.assertEqual(self.skin.focus, "open")
        self.assertEqual(self.actions, ["open", "nested"])

    def test_spatial_focus_and_pressed_controls_exclude_clipped_and_disabled_hits(self):
        self.skin.begin((-1, -1))
        self.surface.set_clip((0, 0, 240, 300))
        self.button("left", (12, 12, 60, 40))
        self.button("right", (90, 12, 80, 40))
        self.button("partly", (220, 12, 50, 40))
        self.button("hidden", (245, 12, 50, 40))
        self.button("disabled", (12, 64, 130, 40), enabled=False)
        self.skin.finish(self.surface)
        self.skin.focus = "left"
        self.assertTrue(self.skin.focus_direction((1, 0)))
        self.assertEqual(self.skin.focus, "right")
        self.assertFalse(self.skin.click((250, 30)))
        self.assertFalse(self.skin.click((30, 80)))
        self.assertTrue(self.skin.press((30, 30)))
        self.assertTrue(self.skin.click((110, 30)))
        self.assertEqual(self.actions, [])
        self.assertTrue(self.skin.press((110, 30)))
        self.assertTrue(self.skin.click((110, 30)))
        self.assertEqual(self.actions, ["right"])
