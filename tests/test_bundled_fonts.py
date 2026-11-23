import hashlib
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

import pygame

from reversi_ex.presentation import fonts
from reversi_ex.presentation.fonts import get_font

ASSETS = Path(__file__).resolve().parents[1] / "assets" / "fonts"
FONT_FILE = "BIZUDPGothic-Regular.ttf"


def glyph_bitmap(font: pygame.font.Font, character: str) -> tuple[tuple[int, int], bytes]:
    surface = font.render(character, True, "white")
    return surface.get_size(), pygame.image.tobytes(surface, "RGBA")


class BundledFontAssetTests(unittest.TestCase):
    def test_vendored_files_match_lock_and_include_ofl(self):
        lock = json.loads((ASSETS / "asset-lock.json").read_text(encoding="utf-8"))
        self.assertEqual(lock["license"], "OFL-1.1")
        self.assertEqual(set(lock["files"]), {FONT_FILE, "OFL.txt"})
        for filename, pin in lock["files"].items():
            with self.subTest(filename=filename):
                digest = hashlib.sha256((ASSETS / filename).read_bytes()).hexdigest()
                self.assertEqual(digest, pin["sha256"])

        license_text = (ASSETS / "OFL.txt").read_text(encoding="utf-8")
        self.assertIn("Copyright 2022 The BIZ UDGothic Project Authors", license_text)
        self.assertIn("SIL OPEN FONT LICENSE Version 1.1", license_text)
        self.assertIn("Versions of the Font Software may be bundled", license_text)
        self.assertIn("contains the above copyright notice and this license", license_text)


class BundledFontRenderingTests(unittest.TestCase):
    def setUp(self):
        pygame.font.init()
        self.addCleanup(pygame.font.quit)

    def test_renders_japanese_and_ui_symbols_in_both_weights(self):
        for bold in (False, True):
            font = get_font(17, bold=bold)
            self.assertIsInstance(font, pygame.font.Font)
            self.assertEqual(font.bold, bold)
            missing_glyph = glyph_bitmap(font, "\U0010ffff")
            for character in "リバーシ対局編集研究黒白履歴盤面…×→▲▼·✓│┃4096BL":
                with self.subTest(bold=bold, character=character):
                    self.assertNotEqual(glyph_bitmap(font, character), missing_glyph)
                    self.assertGreater(font.render(character, True, "white").get_bounding_rect().width, 0)

    def test_font_is_recreated_after_pygame_font_reinitialization(self):
        previous = get_font(19, bold=True)
        self.assertIs(previous, get_font(19, bold=True))
        self.assertIsNot(previous, get_font(19))
        pygame.font.quit()
        pygame.font.init()
        current = get_font(19, bold=True)
        self.assertIsNot(previous, current)
        self.assertGreater(current.size("再開")[0], 0)

    def test_source_and_frozen_paths_resolve_from_another_working_directory(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # The cache owns an open file handle on Windows until its Font is released.
        self.addCleanup(fonts._load_font.cache_clear)
        with chdir(root):
            source = get_font(23)
            bundle = root / "日本語の配布先" / "_internal"
            assets = bundle / "assets" / "fonts"
            assets.mkdir(parents=True)
            with patch.object(sys, "_MEIPASS", str(bundle), create=True):
                with self.assertRaises(FileNotFoundError):
                    get_font(23)
                shutil.copyfile(ASSETS / FONT_FILE, assets / FONT_FILE)
                frozen = get_font(23)

        try:
            self.assertIsNot(source, frozen)
            self.assertEqual(glyph_bitmap(source, "盤"), glyph_bitmap(frozen, "盤"))
        finally:
            del frozen
