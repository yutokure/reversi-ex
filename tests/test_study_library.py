from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import unittest
from unittest.mock import patch

import pygame

from reversi_ex.ai.runtime import SearchRuntime
from reversi_ex.application.match import MatchSession
from reversi_ex.domain import Mode, initial_position
from reversi_ex.presentation.research import ResearchPanel
from reversi_ex.presentation.widgets import CANVAS_SIZE, Skin, Viewport
from reversi_ex.storage.json_files import read_json, write_json
from reversi_ex.storage.study_records import StudyLibrary, load_study, save_study
from reversi_ex.study import StudyDocument, StudyMetadata
from tests.pygame_support import init_dummy_display


def sourced_study(match_id: str, *, name: str = "研究") -> StudyDocument:
    match = MatchSession(match_id, initial_position())
    match.submit_move((5, 4))
    study = StudyDocument.from_match(match, name=name, mode=Mode.NORMAL)
    study.select_node(0)
    study.preview_move((2, 3))
    study.create_branch()
    study.set_annotation("枝の注釈")
    return study


class StudyLibraryTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.library = StudyLibrary(self.root)
        self.fixed = self.root / "study.rexstudy.json"

    def test_all_six_fields_and_exact_source_lookup_after_restart(self):
        study = sourced_study("original", name="ＡＢＣ大会")
        study.set_metadata(StudyMetadata(date(2025, 2, 28), "黒田", "White Smith", ("終盤", "重点"), "次回に再検討"))
        history, selection = study.nodes, study.selected_node
        other = sourced_study("unrelated", name=study.name)
        self.library.save(study)
        self.library.save(other)

        library = StudyLibrary(self.root)
        queries = (
            ("abc大会 黒田", (study,)), ("2025-02-28", (study,)), ("WHITE smith", (study,)),
            ("終盤 重点", (study,)), ("再検討", (study,)), ("多数勝利 8x8 通常", (other, study)),
            ("少数勝利", ()),
        )
        for query, expected in queries:
            with self.subTest(query=query):
                self.assertEqual(tuple(row.document_id for row in library.search(query)),
                                 tuple(item.document_id for item in expected))
        resumed = library.open_for_match("original")
        self.assertEqual(resumed.nodes, history)
        self.assertEqual(resumed.selected_node, selection)
        self.assertEqual(resumed.metadata, study.metadata)
        self.assertIsNone(library.open_for_match("origi"))
        self.assertEqual(library.search("abc", source_match_id="original")[0].source_match_id, "original")
        later = sourced_study("original", name="別の研究")
        self.library.save(later)
        self.assertEqual(library.open_for_match("original").document_id, later.document_id)
        self.assertEqual(library.load(study.document_id).selected_node, selection)

    def test_edit_writes_back_same_document_and_legacy_slots_survive_rollover(self):
        old = sourced_study("old-format", name="旧研究")
        modern = sourced_study("fixed-format", name="固定枠")
        for path, document in ((self.root / "study.json", old), (self.fixed, modern)):
            save_study(path, document)
            payload = read_json(path)
            payload.pop("metadata")
            payload.pop("saved_at_ns")
            write_json(path, payload)
        opened = self.library.open_for_match("old-format")
        self.assertEqual(opened.metadata, StudyMetadata())
        self.assertEqual(self.library.load(modern.document_id).selected_node, modern.selected_node)
        self.assertEqual(len(self.library.search()), 2)

        opened.name = "更新研究"
        opened.set_metadata(StudyMetadata(tags=("編集後",)))
        first = self.library.save(opened)
        self.assertEqual(load_study(self.fixed).name, "更新研究")
        self.assertEqual(load_study(self.root / "study.json").name, "旧研究")
        self.assertEqual(self.library.open_for_match("fixed-format").nodes, modern.nodes)
        opened.name = "再更新"
        self.assertEqual(self.library.save(opened), first)
        self.assertEqual(len(self.library.search()), 2)
        self.assertEqual(self.library.open_for_match("old-format").name, "再更新")
        self.assertEqual(self.library.search("編集後")[0].document_id, opened.document_id)

    def test_archive_and_fixed_slot_replacements_have_recoverable_failures(self):
        study = sourced_study("original")
        archived = self.library.save(study)
        old_fixed = self.fixed.read_bytes()
        old_archive = archived.read_bytes()
        study.name = "新しい名前"
        real_replace = os.replace

        def fail_only(target):
            def replace(source, destination):
                if destination == target:
                    raise OSError("test write failure")
                real_replace(source, destination)
            return replace

        with patch("reversi_ex.storage.json_files.os.replace", side_effect=fail_only(archived)):
            with self.assertRaises(OSError):
                self.library.save(study)
        self.assertEqual(archived.read_bytes(), old_archive)
        self.assertEqual(self.fixed.read_bytes(), old_fixed)
        with patch("reversi_ex.storage.json_files.os.replace", side_effect=fail_only(self.fixed)):
            with self.assertRaises(OSError):
                self.library.save(study)
        self.assertEqual(self.fixed.read_bytes(), old_fixed)
        self.assertEqual(self.library.open_for_match("original").name, "新しい名前")
        self.library.save(study)
        self.assertEqual(load_study(self.fixed).name, "新しい名前")
        self.assertEqual(len(self.library.search()), 1)

    def test_unknown_schema_is_excluded_and_explicit_library_load_checks_identity(self):
        good = sourced_study("good")
        bad = sourced_study("bad")
        self.library.save(good)
        path = self.library.save(bad)
        bad_data = read_json(path)
        bad_data["schema_version"] = 99
        write_json(path, bad_data)
        self.fixed.unlink()
        self.assertEqual([entry.document_id for entry in self.library.search()], [good.document_id])
        with self.assertRaisesRegex(ValueError, "schema version"):
            self.library.load(bad.document_id)
        save_study(path, good)
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.library.load(bad.document_id)

    def test_pygame_edits_searches_and_opens_the_saved_study(self):
        if os.environ.get("REVERSI_RX07_NATIVE_VIDEO"):
            pygame.display.init()
        else:
            init_dummy_display()
        self.addCleanup(pygame.display.quit)
        pygame.font.init()
        self.addCleanup(pygame.font.quit)
        screen = pygame.display.set_mode((1024, 720))
        viewport = Viewport.fit(screen.size)
        canvas = pygame.Surface(CANVAS_SIZE)
        skin = Skin(language="ja")
        runtime = SearchRuntime()
        self.addCleanup(runtime.wait_closed, 4)
        self.addCleanup(runtime.close)
        original = sourced_study("source", name="元棋譜")
        opened = []
        editor = ResearchPanel(original, runtime, save_dir=self.root)

        def buttons(panel):
            skin.begin((-1, -1))
            panel.draw(canvas, skin, pygame.Rect(744, 286, 462, 419))
            screen.blit(pygame.transform.smoothscale(canvas, viewport.rect.size), viewport.rect)
            pygame.display.flip()
            return {button.key: button.rect.center for button in skin.buttons}

        def click(panel, key):
            self.assertTrue(skin.click(buttons(panel)[f"research-{key}"]))

        def key(panel, code, mod=0):
            self.assertTrue(panel.handle(pygame.event.Event(pygame.KEYDOWN, key=code, mod=mod), viewport))

        def field(panel, name, text):
            click(panel, f"library-{name}")
            key(panel, pygame.K_a, pygame.KMOD_CTRL)
            self.assertTrue(panel.handle(pygame.event.Event(pygame.TEXTEDITING, text="変換中", start=0, length=3)))
            self.assertTrue(panel.handle(pygame.event.Event(pygame.TEXTINPUT, text=text)))
            key(panel, pygame.K_RETURN)

        click(editor, "library")
        click(editor, "library-view")
        field(editor, "name", "対局研究")
        field(editor, "played_on", "2025-02-28")
        field(editor, "black_player", "黒田")
        field(editor, "white_player", "White")
        field(editor, "tags", "終盤、練習, 終盤")
        field(editor, "memo", "次回に再検討")
        self.assertEqual(original.metadata.tags, ("終盤", "練習"))
        field(editor, "played_on", "2025-02-30")
        self.assertIn("実在する日付", editor.notice)
        key(editor, pygame.K_ESCAPE)
        self.assertIn("research-cancel-text", buttons(editor))
        key(editor, pygame.K_TAB)
        self.assertEqual(skin.focus, "research-cancel-text")
        key(editor, pygame.K_RETURN)
        skin.language_id = "en"
        field(editor, "played_on", "2025-02-30")
        self.assertIn("valid date", editor.notice)
        click(editor, "cancel-text")
        self.assertEqual(original.metadata.played_on, date(2025, 2, 28))
        click(editor, "library-save")

        active = ResearchPanel(sourced_study("another"), runtime, save_dir=self.root, on_open=opened.append)
        click(active, "library")
        field(active, "search", "黒田 多数勝利 終盤 再検討")
        click(active, f"library-open-{original.document_id}")
        self.assertEqual([item.document_id for item in opened], [original.document_id])
        self.assertEqual(opened[0].metadata, original.metadata)
        self.assertEqual(opened[0].selected_node, original.selected_node)
        active.stop()
        editor.stop()
