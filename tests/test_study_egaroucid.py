from datetime import date
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import pygame

from reversi_ex.ai.runtime import SearchRuntime
from reversi_ex.domain import Cell, Mode, initial_position
from reversi_ex.presentation.research import ResearchPanel
from reversi_ex.presentation.widgets import Skin
from reversi_ex.storage.study_records import load_study, save_study
from reversi_ex.study import StudyDocument, StudyMetadata
from reversi_ex.study.standard import (
    format_standard_position, format_standard_transcript, parse_egaroucid_game_json, parse_standard_transcript,
)
from tests.pygame_support import init_dummy_display


FIXTURES = Path(__file__).with_name("fixtures") / "egaroucid"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8-sig")


class EgaroucidStudyImportTest(unittest.TestCase):
    def test_unmodified_public_gui_output_replays_known_probe_and_metadata(self):
        study = parse_egaroucid_game_json(fixture("gui-v7.8.4-game-files.json"))
        expected = parse_standard_transcript("f5d6c3d3")
        self.assertEqual(study.mainline, expected.mainline)
        self.assertEqual(
            study.metadata, StudyMetadata(date(2000, 1, 2), "Black 日本語", "White 中文", memo="memo, comma\n日本語と中文"),
        )
        self.assertEqual(
            format_standard_position(study.displayed_position),
            "..................BW.......WB......WBB.....W.................... B",
        )

    def test_fixed_writer_complete_game_replays_passes_and_final_disc_count(self):
        study = parse_egaroucid_game_json("\ufeff" + fixture("forced-pass.json"), name="実データ")
        self.assertEqual(study.name, "実データ")
        self.assertIsNone(study.source_match_id)
        self.assertIs(study.mode, Mode.NORMAL)
        self.assertEqual(study.initial_position, initial_position())
        self.assertEqual(study.metadata, StudyMetadata(date(2026, 10, 30), "黒田", "White ♙", memo="固定ソース\nforced pass"))
        self.assertTrue(format_standard_transcript(study).startswith("d3c3b3b2"))
        self.assertEqual([(node.node_id, node.passed) for node in study.mainline if node.passed is not None], [
            (19, Cell.BLACK), (21, Cell.BLACK), (23, Cell.BLACK), (51, Cell.BLACK),
        ])
        result = study.selected_node.result
        self.assertEqual((result.counts.black, result.counts.white, result.winner), (19, 45, Cell.WHITE))

        with TemporaryDirectory() as folder:
            path = Path(folder) / "import.rexstudy.json"
            save_study(path, study)
            restored = load_study(path)
            self.assertEqual(restored.mainline, study.mainline)
            self.assertEqual(restored.metadata, study.metadata)
            self.assertEqual(restored.selected_node, study.selected_node)

    def test_fixed_writer_edited_white_start_uses_side_relative_bitboards(self):
        study = parse_egaroucid_game_json(fixture("edited-start.json"))
        self.assertEqual(
            format_standard_position(study.initial_position),
            "WWWWWB..WWWWB...WBBB......BBB......BBB.......................... W",
        )
        self.assertEqual([node.move for node in study.mainline if node.move], [(6, 0), (5, 1), (4, 2)])
        self.assertIs(study.selected_node.position.side_to_move, Cell.WHITE)
        self.assertIsNone(study.selected_node.result)
        self.assertEqual(study.metadata.memo, "途中からの局面")

    def test_writer_date_text_is_normalized_or_preserved_with_the_memo(self):
        # The pinned writer copies a supplied date unchanged (game_editor_scene.hpp:39).
        record = json.loads(fixture("edited-start.json"))
        expected = parse_egaroucid_game_json(json.dumps(record))
        memo = expected.metadata.memo
        cases = (
            ("2000/01/02", date(2000, 1, 2), memo),
            (" 2000/1/2 ", date(2000, 1, 2), memo),
            ("", None, memo),
            ("2000-02-30", None, memo + "\n\nEgaroucid date: 2000-02-30"),
            (" 冬の対局 ", None, memo + "\n\nEgaroucid date:  冬の対局 "),
        )
        with TemporaryDirectory() as folder:
            path = Path(folder) / "import.rexstudy.json"
            for raw_date, calendar_date, saved_memo in cases:
                with self.subTest(date=raw_date):
                    imported = parse_egaroucid_game_json(json.dumps({**record, "date": raw_date}))
                    self.assertEqual(imported.mainline, expected.mainline)
                    self.assertEqual(imported.metadata, StudyMetadata(calendar_date, "黒", "白", memo=saved_memo))
                    save_study(path, imported)
                    self.assertEqual(load_study(path).metadata, imported.metadata)

            saved = json.loads(path.read_text(encoding="utf-8"))
            saved["metadata"]["played_on"] = "2000/01/02"
            path.write_text(json.dumps(saved), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_study(path)

    def test_rejects_tampered_history_and_foreign_json(self):
        source = fixture("forced-pass.json")
        bad_cases = (
            ("policy pair", lambda record: record["5"].update(policy=11), "Move 1 .*does not match"),
            ("illegal move", lambda record: record["4"].update(next_policy=63), r"Move 1 \(a1\): illegal"),
            ("turn", lambda record: record["5"].update(player=0), "Move 1 .*does not match"),
            ("overlapping masks", lambda record: record["5"].update(board_player=record["5"]["board_opponent"]),
             "inconsistent disc bitboards"),
            ("gap", lambda record: record.pop("5"), "gap in its position history"),
            ("boolean policy", lambda record: record["4"].update(next_policy=True), "invalid next_policy"),
            ("missing metadata", lambda record: record.pop("memo"), "does not match"),
            ("nontext date", lambda record: record.update(date=20000102), "must be text"),
            ("bad move with free-form date", lambda record: (
                record.update(date="winter session"), record["4"].update(next_policy=63),
            ), r"Move 1 \(a1\): illegal"),
            ("wrong final counts", lambda record: record.update(black_discs=18), "terminal board"),
        )
        for label, change, message in bad_cases:
            with self.subTest(label=label):
                record = json.loads(source)
                change(record)
                with self.assertRaisesRegex(ValueError, message):
                    parse_egaroucid_game_json(json.dumps(record))
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            parse_egaroucid_game_json(source.replace('"black_discs": 19,', '"black_discs": 19, "black_discs": 19,'))
        with self.assertRaisesRegex(ValueError, "game JSON fields"):
            parse_egaroucid_game_json('{"type":"study","schema_version":1}')

    def test_research_import_previews_before_opening_and_clears_a_failed_preview(self):
        init_dummy_display()
        self.addCleanup(pygame.display.quit)
        pygame.font.init()
        self.addCleanup(pygame.font.quit)
        screen = pygame.display.set_mode((500, 440))
        skin = Skin()
        runtime = SearchRuntime()
        self.addCleanup(runtime.wait_closed, 4)
        self.addCleanup(runtime.close)
        original = StudyDocument(initial_position())
        opened = []
        with TemporaryDirectory() as folder:
            root = Path(folder)
            panel = ResearchPanel(original, runtime, save_dir=root, on_open=opened.append)

            def render():
                skin.begin((-1, -1))
                panel.draw(screen, skin, screen.get_rect().inflate(-20, -20))
                return {button.key: button.rect.center for button in skin.buttons}

            def click(key):
                self.assertTrue(skin.click(render()[f"research-{key}"]))

            path = root / "egaroucid.json"
            path.write_text(fixture("edited-start.json"), encoding="utf-8-sig")
            click("files")
            click("import-egaroucid")
            self.assertIn("research-accept-import", render())
            self.assertEqual(opened, [])
            path.write_text("{}", encoding="utf-8")
            click("import-egaroucid")
            self.assertNotIn("research-accept-import", render())
            self.assertEqual(original.nodes, original.mainline)
            self.assertEqual(opened, [])

            record = json.loads(fixture("gui-v7.8.4-game-files.json"))
            path.write_text(json.dumps({**record, "date": "2000/01/02"}), encoding="utf-8")
            click("import-egaroucid")
            click("accept-import")
            self.assertEqual(len(opened), 1)
            self.assertEqual(opened[0].metadata.played_on, date(2000, 1, 2))
            self.assertEqual(opened[0].metadata.memo, "memo, comma\n日本語と中文")
            self.assertEqual(original.displayed_position, initial_position())
