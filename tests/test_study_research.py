from dataclasses import replace
import csv
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
from unittest.mock import patch

import pygame

from reversi_ex.ai.native import NativeCandidate, NativeResult
from reversi_ex.ai.profiles import master_ms_options
from reversi_ex.ai.result import CandidateRange, ExCandidate
from reversi_ex.ai.runtime import RULES_ID, SearchReply, SearchRuntime
from reversi_ex.analysis.export import export_analysis_csv
from reversi_ex.analysis.study_analysis import NodeEvaluation
from reversi_ex.application.configuration import AnalysisConfig, MatchSettings
from reversi_ex.application.game import GameSession, StudySource
from reversi_ex.domain import Cell, Mode, Victory, assemble_dungeon_position, initial_position, legal_moves
from reversi_ex.presentation.research import ResearchPanel
from reversi_ex.presentation.research_graph import draw_graph
from reversi_ex.presentation.widgets import CANVAS_SIZE, Skin, Viewport
from reversi_ex.storage.legacy_board import parse_legacy_board, serialize_legacy_board
from reversi_ex.storage.match_records import load_match, save_match
from reversi_ex.storage.study_records import StudyLibrary, load_study, load_study_analysis
from reversi_ex.study import StudyDocument
from reversi_ex.study.openings import OpeningTable
from reversi_ex.study.standard import (
    format_standard_position, format_standard_transcript, parse_standard_position, parse_standard_transcript,
)
from tests.test_analysis_study import RecordedRuntime, result_for
from tests.pygame_support import init_dummy_display


def wait_for(panel, ready, timeout=8):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        panel.update()
        if ready():
            return
        sleep(0.01)
    raise AssertionError(f"Research did not finish: {panel.analysis.progress}, {panel.analysis.current_reply}")


class StudyResearchTest(unittest.TestCase):
    def open_display(self):
        if os.environ.get("REVERSI_RX07_NATIVE_VIDEO"):
            pygame.display.init()
        else:
            init_dummy_display()
        self.addCleanup(pygame.display.quit)
        pygame.font.init()
        self.addCleanup(pygame.font.quit)
        return pygame.display.set_mode((1024, 720))

    def test_standard_formats_and_opening_capability(self):
        imported = parse_standard_transcript("F5 d6")
        self.assertIsNone(imported.source_match_id)
        self.assertEqual(format_standard_transcript(imported), "f5d6")
        self.assertEqual(imported.mainline[1].move, (5, 4))
        self.assertEqual(imported.mainline[2].move, (3, 5))
        self.assertEqual(parse_standard_position(format_standard_position(imported.displayed_position)),
                         imported.displayed_position)
        external = parse_standard_position("01X....." + "." * 56 + " w")
        legacy = parse_legacy_board("\n".join(("01X.....", *("........",) * 7)))
        self.assertEqual(tuple(external.stones[:3]), (Cell.BLACK, Cell.WHITE, Cell.BLACK))
        self.assertEqual(legacy.topology.wall_mask[:3], bytes((0, 1, 1)))
        self.assertIs(external.side_to_move, Cell.WHITE)
        with self.assertRaisesRegex(ValueError, "Move 2 .*a1"):
            parse_standard_transcript("f5a1")
        with self.assertRaisesRegex(ValueError, "Move 2 .*f"):
            parse_standard_transcript("f5f")
        forced_pass = "d3c3b3b2b1a1c4c1c2d2d1e1a2a3f5e2f1g1"
        implicit = parse_standard_transcript(forced_pass + "f2")
        explicit = parse_standard_transcript(forced_pass + "PA f2")
        self.assertEqual(implicit.mainline, explicit.mainline)
        pass_node, = (node for node in explicit.mainline if node.passed is not None and
                      explicit.mainline[node.parent_id].move == (6, 0))
        self.assertEqual(explicit.mainline[pass_node.node_id + 1].move, (5, 1))
        self.assertEqual(format_standard_transcript(explicit), forced_pass + "f2")
        with self.assertRaises(ValueError):
            format_standard_position(initial_position(Mode.LEAST))
        table = OpeningTable.basic(japanese=True)
        self.assertEqual(table.name(imported.displayed_position), "縦取り")
        self.assertEqual(dict(table.suggestions(imported.mainline[1].position)), {
            (3, 5): "縦取り", (5, 5): "斜め取り", (5, 3): "平行取り",
        })
        self.assertEqual(table.suggestions(initial_position(Mode.LEAST)), ())

    def test_terminal_study_can_edit_but_cannot_start_a_match(self):
        study = StudyDocument(parse_legacy_board("BBBB\nBBBB\nB...\n....", victory=Victory.LEAST))
        self.assertFalse(study.origin().can_start_match)
        self.assertEqual(study.origin().position, study.displayed_position)
        with self.assertRaisesRegex(ValueError, "neither color"):
            study.origin(for_match=True)

    def test_shared_windows_runtime_all_six_modes_and_source_protection(self):
        dungeon = assemble_dungeon_position(
            8, 9, tuple(tuple(y not in (0, 8) and x not in (0, 7) for x in range(8)) for y in range(9)),
            (3, 3),
        )
        sandbox = parse_legacy_board("#....\n..WB.\n..BW.\n.....", side_to_move=Cell.WHITE)
        runtime = SearchRuntime()
        self.addCleanup(runtime.wait_closed, 4)
        self.addCleanup(runtime.close)
        config = AnalysisConfig.choose("ex", "very_easy", visible=True)
        cases = {
            Mode.NORMAL: initial_position(),
            Mode.CORNER_WALLS: initial_position(Mode.CORNER_WALLS),
            Mode.LEAST: initial_position(Mode.LEAST, 6, 7),
            Mode.RIVER64: initial_position(Mode.RIVER64),
            Mode.SANDBOX: sandbox,
            Mode.DUNGEON: dungeon,
        }
        with TemporaryDirectory() as directory:
            for mode, position in cases.items():
                with self.subTest(mode=mode):
                    settings = MatchSettings(black=None, white=None)
                    game = GameSession.start(position, settings=settings, mode=mode, animate=False)
                    first, second = legal_moves(position)[:2]
                    game.submit_move(first.coordinate)
                    game.show_first()
                    original = game.history, game.displayed, game.settings, game.reward
                    doc = StudyDocument.from_match(game, analysis_config=config)
                    save_dir = Path(directory) / mode.value
                    panel = ResearchPanel(doc, runtime, save_dir=save_dir)
                    panel.update()
                    wait_for(panel, lambda: panel.analysis.current_reply is not None)
                    current = panel.analysis.current_reply
                    self.assertIsNotNone(current.result.score, current)
                    self.assertTrue(current.result.candidates)
                    self.assertTrue(panel.preview_move(second.coordinate))
                    origin = doc.origin(for_match=True)
                    derived = GameSession.start(
                        origin.position, settings=settings, mode=mode, animate=False,
                        study_source=StudySource(origin.document_id, origin.node_id, origin.preview_move),
                    )
                    self.assertNotEqual(derived.match_id, game.match_id)
                    self.assertEqual(derived.initial_position, doc.displayed_position)
                    self.assertEqual(origin.mode, mode)
                    self.assertEqual(derived.study_source.preview_move, second.coordinate)
                    panel.create_branch()
                    doc.set_annotation("別案")
                    panel.select_node(0)
                    panel.preview_move(first.coordinate)
                    panel.create_branch()
                    doc.set_annotation("本譜と同手を別枝に保存")
                    panel.analysis.start_full()
                    wait_for(panel, lambda: not panel.analysis.full_pending)
                    self.assertEqual(panel.analysis.progress, (len(doc.mainline), len(doc.mainline)))
                    self.assertFalse(panel.analysis.issues)
                    panel.save()
                    loaded = load_study(save_dir / "study.rexstudy.json")
                    self.assertEqual(loaded.nodes, doc.nodes)
                    self.assertEqual(loaded.selected_node, doc.selected_node)
                    self.assertEqual(loaded.origin().mode, mode)
                    restored_origin = loaded.origin(for_match=True)
                    self.assertEqual(GameSession.start(
                        restored_origin.position, settings=settings, mode=restored_origin.mode, animate=False,
                    ).initial_position, loaded.displayed_position)
                    loaded_panel = ResearchPanel(loaded, runtime, save_dir=save_dir)
                    self.assertEqual(loaded_panel.analysis.evaluations, panel.analysis.evaluations)
                    cache_file, = save_dir.glob("*.analysis.json")
                    self.assertTrue(load_study_analysis(cache_file, loaded))
                    cache_file.unlink()
                    self.assertEqual(load_study(save_dir / "study.rexstudy.json").nodes, doc.nodes)
                    self.assertEqual((game.history, game.displayed, game.settings, game.reward), original)
                    panel.stop()

    def test_pygame_buttons_preview_import_annotations_and_export_files(self):
        window = self.open_display()
        viewport = Viewport.fit(window.size)
        runtime = SearchRuntime()
        self.addCleanup(runtime.wait_closed, 4)
        self.addCleanup(runtime.close)
        doc = parse_standard_transcript("f5d6")
        doc.set_analysis_config(AnalysisConfig.choose("ex", "easy", visible=True))
        edits, matches, opened = [], [], []
        with TemporaryDirectory() as directory:
            path = Path(directory)
            panel = ResearchPanel(doc, runtime, save_dir=path, on_edit=edits.append,
                                  on_play=matches.append, on_open=opened.append)
            skin = Skin()
            surface = pygame.Surface(CANVAS_SIZE)

            def click(key):
                skin.begin((-1, -1))
                panel.draw(surface, skin, pygame.Rect(744, 286, 462, 419))
                window.blit(pygame.transform.smoothscale(surface, viewport.rect.size), viewport.rect)
                pygame.display.flip()
                selected = next(button for button in skin.buttons if button.key == f"research-{key}")
                self.assertTrue(skin.click(selected.rect.center))

            panel.select_node(0)
            wait_for(panel, lambda: panel.analysis.current_reply is not None)
            with patch("reversi_ex.presentation.research.pygame.time.get_ticks", return_value=1000) as ticks:
                click("pv")
                first_preview = doc.preview_position
                ticks.return_value = 1600
                panel.update()
                self.assertNotEqual(doc.preview_position, first_preview)
                self.assertEqual(doc.nodes, doc.mainline)
                self.assertTrue(panel.handle(pygame.event.Event(pygame.KEYDOWN, key=pygame.K_ESCAPE)))
                self.assertIsNotNone(doc.preview_position)
            click("clear-preview")
            click("candidates")
            click("candidate-page")
            candidate = panel.analysis.current_reply.result.candidates[3]
            click(f"candidate-{candidate.move}")
            self.assertEqual(len(doc.nodes), len(doc.mainline))
            click("edit")
            click("play")
            self.assertEqual(edits, matches)
            self.assertEqual(edits[0].position, doc.displayed_position)
            click("branch")
            click("timeline")
            click("annotation")
            self.assertTrue(panel.handle(pygame.event.Event(pygame.TEXTINPUT, text="試案")))
            self.assertTrue(panel.handle(pygame.event.Event(pygame.KEYDOWN, key=pygame.K_RETURN)))
            self.assertEqual(doc.selected_node.annotation, "試案")
            click("files")
            click("png")
            click("csv")
            click("save")
            self.assertEqual(pygame.image.load(path / "board.png").get_size(), (880, 880))
            self.assertIn("profile_fingerprint", (path / "analysis.csv").read_text(encoding="utf-8-sig"))
            (path / "transcript.txt").write_text("f5d6", encoding="utf-8")
            click("import-transcript")
            self.assertEqual(opened, [])
            click("accept-import")
            self.assertEqual(format_standard_transcript(opened[0]), "f5d6")
            self.assertEqual(doc.selected_node.annotation, "試案")
            click("clear-cache")
            self.assertEqual(load_study(path / "study.rexstudy.json").selected_node.annotation, "試案")
            large = initial_position(Mode.SANDBOX, 64, 64)
            (path / "board.txt").write_text(serialize_legacy_board(large), encoding="utf-8")
            skin.language_id = "en"
            click("import-legacy")
            click("accept-import")
            self.assertEqual(opened[-1].displayed_position, large)
            panel.stop()

    def test_research_shortcuts_and_escape_preserve_ime_and_reject_late_work(self):
        window = self.open_display()
        viewport = Viewport.fit(window.size)
        canvas = pygame.Surface(CANVAS_SIZE)
        bounds = pygame.Rect(744, 286, 462, 419)
        for language in ("ja", "en"):
            with self.subTest(language=language), TemporaryDirectory() as directory:
                doc = parse_standard_transcript("f5d6")
                doc.set_analysis_config(AnalysisConfig.choose("ex", "easy", visible=True))
                runtime = RecordedRuntime()
                panel = ResearchPanel(doc, runtime, save_dir=Path(directory))
                skin = Skin(language=language)

                def send(kind, **data):
                    return panel.handle(pygame.event.Event(kind, **data), viewport)

                def key(code):
                    self.assertTrue(send(pygame.KEYDOWN, key=code, mod=0))

                def draw():
                    skin.begin((-1, -1))
                    panel.draw(canvas, skin, bounds)
                    window.blit(pygame.transform.smoothscale(canvas, viewport.rect.size), viewport.rect)
                    pygame.display.flip()

                def click(name):
                    draw()
                    button = next(button for button in skin.buttons if button.key == f"research-{name}")
                    self.assertTrue(skin.click(button.rect.center))

                key(pygame.K_PAGEUP)
                self.assertEqual(doc.selected_node.node_id, 1)
                key(pygame.K_PAGEDOWN)
                self.assertEqual(doc.selected_node.node_id, 2)
                key(pygame.K_v)
                self.assertFalse(doc.analysis_config.visible)
                key(pygame.K_a)
                self.assertTrue(doc.analysis_config.visible)
                self.assertTrue(panel.analysis.current_pending)
                request = runtime.submitted[-1]
                runtime.complete(request)
                panel.update()
                self.assertEqual(len(panel.analysis.evaluations), 1)
                click("timeline")
                draw()
                graph = next(button for button in skin.buttons if button.key == "research-graph-2")
                unfocused = canvas.copy()
                skin.focus = graph.key
                draw()
                self.assertNotEqual(pygame.image.tobytes(canvas.subsurface(graph.rect), "RGB"),
                                    pygame.image.tobytes(unfocused.subsurface(graph.rect), "RGB"))

                move = legal_moves(doc.selected_node.position)[0].coordinate
                self.assertTrue(panel.preview_move(move))
                panel.create_branch()
                key(pygame.K_m)
                self.assertEqual(doc.selected_node.node_id, 2)
                self.assertEqual(len(doc.nodes), 4)
                key(pygame.K_a)
                self.assertTrue(panel.analysis.current_pending)
                current = runtime.submitted[-1]
                panel.analysis.start_full()
                full = runtime.submitted[-1]
                self.assertTrue(panel.preview_move(move))
                with patch("pygame.key.set_text_input_rect") as ime_position:
                    click("annotation")
                    self.assertGreater(ime_position.call_args.args[0].x, viewport.rect.centerx)
                    self.assertLess(ime_position.call_args.args[0].right, window.width)
                    hidpi = Viewport.fit(window.size, window_size=(512, 360))
                    panel.handle(pygame.event.Event(pygame.MOUSEMOTION, pos=(0, 0)), hidpi)
                    self.assertLess(ime_position.call_args.args[0].right, hidpi.window_rect.right)
                self.assertTrue(send(pygame.TEXTINPUT, text="メモ"))
                self.assertTrue(send(pygame.TEXTEDITING, text="変換中", start=0, length=3))
                key(pygame.K_ESCAPE)
                self.assertIsNone(doc.preview_position)
                self.assertTrue(panel.analysis.current_pending)
                key(pygame.K_ESCAPE)
                self.assertIn(current, runtime.stopped)
                self.assertIn(full, runtime.stopped)
                self.assertFalse(panel.analysis.full_pending)
                for code in (pygame.K_v, pygame.K_a, pygame.K_m, pygame.K_PAGEUP,
                             pygame.K_RETURN, pygame.K_BACKSPACE, pygame.K_TAB, pygame.K_ESCAPE):
                    key(code)
                with patch.object(skin, "text", wraps=skin.text) as draw_text:
                    draw()
                    labels = [call.args[1] for call in draw_text.call_args_list]
                    self.assertIn("変換中", labels)
                    self.assertIn("形勢・棋譜" if language == "ja" else "Timeline", labels)
                self.assertEqual(doc.selected_node.annotation, "")
                self.assertEqual(doc.selected_node.node_id, 2)
                runtime.complete(current)
                runtime.complete(full)
                panel.update()
                self.assertEqual(len(panel.analysis.evaluations), 1)
                self.assertTrue(send(pygame.TEXTINPUT, text="変換済み"))
                key(pygame.K_KP_ENTER)
                self.assertEqual(doc.selected_node.annotation, "メモ変換済み")
                self.assertEqual(format_standard_transcript(doc), "f5d6")

    def test_page_keys_keep_branch_path_instead_of_crossing_to_adjacent_id(self):
        with TemporaryDirectory() as directory:
            doc = parse_standard_transcript("f5d6")
            panel = ResearchPanel(doc, RecordedRuntime(), save_dir=Path(directory))
            panel.select_node(0)
            self.assertTrue(panel.preview_move((3, 2)))
            panel.create_branch()
            branch = doc.selected_node
            for key, expected in ((pygame.K_PAGEUP, doc.mainline[0]), (pygame.K_PAGEDOWN, branch)):
                self.assertTrue(panel.handle(pygame.event.Event(pygame.KEYDOWN, key=key)))
                self.assertEqual(doc.selected_node, expected)

    def test_delete_branch_preserves_saved_ids_annotations_cache_and_derived_match(self):
        window = self.open_display()
        root = Path(self.enterContext(TemporaryDirectory()))
        config = AnalysisConfig.choose("ex", "very_easy", visible=True)
        doc = parse_standard_transcript("f5d6")
        doc.set_analysis_config(config)
        mainline = doc.mainline
        runtime = RecordedRuntime()
        panel = ResearchPanel(doc, runtime, save_dir=root)
        doc.select_node(0)
        doc.preview_move((3, 2))
        fork = doc.create_branch()
        doc.select_node(0)
        doc.preview_move((2, 3))
        sibling = doc.create_branch()
        doc.select_node(fork.node_id)
        doc.preview_move(legal_moves(fork.position)[0].coordinate)
        child = doc.create_branch()
        doc.set_annotation("参照元の注釈")
        origin = doc.origin(for_match=True)
        match = GameSession.start(
            origin.position, mode=Mode.NORMAL, study_source=StudySource(origin.document_id, origin.node_id, None),
        )
        save_match(root / "derived.json", match)

        old_result = result_for(child.position)
        cache = NodeEvaluation(child.node_id, child.position.position_hash, config.profile, None, RULES_ID,
                               "builtin", old_result)
        native = replace(cache, result=replace(old_result, backend="ex-native-v6-test"))
        panel.analysis.restore((cache, native))
        panel.select_node(fork.node_id)
        stale_request = runtime.submitted[-1]
        self.assertEqual(stale_request.node_id, fork.node_id)
        self.assertEqual(doc.history_line_ids, (0, fork.node_id, child.node_id))

        skin = Skin(language="en", text_scale=1.5)
        canvas = pygame.Surface(CANVAS_SIZE)
        viewport = Viewport.fit(window.get_size())

        def draw():
            skin.begin((-1, -1))
            panel.draw(canvas, skin, pygame.Rect(744, 286, 462, 419))
            skin.finish(canvas)
            window.blit(pygame.transform.smoothscale(canvas, viewport.rect.size), viewport.rect)
            pygame.display.flip()
            return {button.key: button for button in skin.buttons}

        def click(key):
            button = draw()[f"research-{key}"]
            raw = viewport.rect.topleft
            point = (raw[0] + (button.rect.centerx * viewport.rect.width) // CANVAS_SIZE[0],
                     raw[1] + (button.rect.centery * viewport.rect.height) // CANVAS_SIZE[1])
            for kind in (pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP):
                event = pygame.event.Event(kind, button=1, pos=point)
                if not panel.handle(event, viewport):
                    action = skin.press if kind == pygame.MOUSEBUTTONDOWN else skin.click
                    self.assertTrue(action(viewport.logical(point)))

        click("timeline")
        self.assertIn(f"research-graph-{child.node_id}", draw())
        self.assertEqual({series.backend for series in panel._series}, {"ex-python", "ex-native-v6-test"})
        click("graph-0")
        self.assertEqual(doc.history_line_ids, (0, fork.node_id, child.node_id))
        click(f"graph-{fork.node_id}")
        stale_request = runtime.submitted[-1]
        click("branches")
        click("delete-branch")
        self.assertEqual(set(draw()), {"research-cancel-delete", "research-confirm-delete"})
        self.assertTrue(panel.handle(pygame.event.Event(pygame.KEYDOWN, key=pygame.K_ESCAPE), viewport))
        self.assertEqual(doc.visible_branches, (fork, sibling, doc.node_by_id(child.node_id)))
        click("delete-branch")
        click("confirm-delete")
        self.assertIn(stale_request, runtime.cancelled)
        runtime.complete(stale_request)
        panel.update()
        self.assertEqual(panel.analysis.evaluations, (cache, native))
        self.assertEqual(doc.selected_node, mainline[0])
        self.assertEqual(doc.visible_branches, (sibling,))
        self.assertEqual(doc.retired_branch_roots, (fork.node_id,))
        self.assertNotIn("research-delete-branch", draw())
        self.assertNotIn(f"research-branch-{fork.node_id}", draw())
        with self.assertRaises(ValueError):
            doc.select_node(child.node_id)
        with self.assertRaises(ValueError):
            doc.retire_branch(mainline[1].node_id)
        click("timeline")
        self.assertNotIn(f"research-graph-{child.node_id}", draw())
        self.assertFalse(panel._series)

        click("files")
        click("save")
        path = root / "study.rexstudy.json"
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(saved["schema_version"], 2)
        self.assertEqual(saved["retired_branch_roots"], [fork.node_id])
        self.assertEqual([row["node_id"] for row in saved["branches"]],
                         [fork.node_id, sibling.node_id, child.node_id])
        library = StudyLibrary(root)
        self.assertEqual(library.search()[0].document_id, doc.document_id)
        loaded = library.load(doc.document_id)
        self.assertEqual(loaded.mainline, mainline)
        self.assertEqual(loaded.visible_branches, (sibling,))
        historical = loaded.node_by_id(load_match(root / "derived.json").study_source.node_id)
        self.assertEqual(historical.position, match.initial_position)
        self.assertEqual(historical.annotation, "参照元の注釈")
        evaluations = load_study_analysis(panel._cache_path, loaded)
        self.assertEqual(evaluations, (cache, native))
        export_analysis_csv(root / "analysis.csv", loaded, evaluations)
        with (root / "analysis.csv").open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual({row["node_id"] for row in rows}, {str(child.node_id)})
        self.assertEqual({row["branch_retired"] for row in rows}, {"True"})
        self.assertIn("ex-native-v6-test", {row["backend"] for row in rows})

        loaded.preview_move(fork.move)
        recreated = loaded.create_branch()
        self.assertEqual(recreated.node_id, child.node_id + 1)
        self.assertEqual(recreated.position, fork.position)
        self.assertTrue(loaded.is_retired(fork.node_id))

        # With the parent hidden, its children can only be recovered through it.
        with self.assertRaisesRegex(ValueError, "root of a deleted branch"):
            loaded.restore_branch(child.node_id, descendants=True)
        loaded.restore_branch(fork.node_id, descendants=False)
        library.save(loaded)
        partly_restored = library.load(doc.document_id)
        self.assertEqual(partly_restored.retired_branch_roots, (child.node_id,))
        self.assertEqual(partly_restored.selected_node.node_id, fork.node_id)
        self.assertIn(recreated, partly_restored.visible_branches)
        partly_restored.restore_branch(child.node_id, descendants=False)
        self.assertEqual(partly_restored.selected_node.annotation, "参照元の注釈")
        self.assertEqual(tuple(partly_restored.history_line_ids), (0, fork.node_id, child.node_id))

        click("branches")
        click("deleted-branches")
        self.assertIn(f"research-trash-{fork.node_id}", draw())
        self.assertTrue(panel.handle(pygame.event.Event(pygame.KEYDOWN, key=pygame.K_ESCAPE), viewport))
        self.assertEqual(doc.retired_branch_roots, (fork.node_id,))
        click("deleted-branches")
        buttons = draw()
        for _ in buttons:
            panel.handle(pygame.event.Event(pygame.KEYDOWN, key=pygame.K_TAB, mod=0), viewport)
            if skin.focus == "research-restore-tree":
                break
        self.assertEqual(skin.focus, "research-restore-tree")
        self.assertTrue(panel.handle(pygame.event.Event(pygame.KEYDOWN, key=pygame.K_RETURN), viewport))
        self.assertEqual(doc.selected_node.node_id, fork.node_id)
        self.assertIn(f"research-branch-{fork.node_id}", draw())
        self.assertEqual(doc.retired_branch_roots, ())
        click("timeline")
        self.assertIn(f"research-graph-{child.node_id}", draw())
        self.assertEqual({series.backend for series in panel._series}, {"ex-python", "ex-native-v6-test"})
        click("files")
        click("save")
        recovered = library.load(doc.document_id)
        self.assertEqual(recovered.nodes, doc.nodes)
        self.assertEqual(recovered.retired_branch_roots, ())
        self.assertEqual(load_study_analysis(panel._cache_path, recovered), (cache, native))
        saved["branches"][0]["node_id"] = child.node_id
        path.write_text(json.dumps(saved), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "branch ID"):
            load_study(path)

    def test_staged_pv_steps_back_across_a_pass_without_changing_the_tree(self):
        with TemporaryDirectory() as directory:
            moves = "d3c3b3b2b1a1c4c1c2d2d1e1a2a3f5e2f1g1f2"
            doc = parse_standard_transcript(moves)
            pass_index = next(index for index, node in enumerate(doc.mainline)
                              if node.passed is not None and doc.mainline[index - 1].move == (6, 0))
            panel = ResearchPanel(doc, RecordedRuntime(), save_dir=Path(directory))
            panel.select_node(doc.mainline[pass_index - 2].node_id)
            root = doc.selected_node
            original = doc.nodes
            pv = ((6, 0), (5, 1))
            panel._step_pv(pv, True)
            self.assertEqual(doc.preview_progress, (1, 2))
            self.assertIsNotNone(doc.preview_node.passed)
            panel._step_pv(pv, True)
            self.assertEqual(doc.preview_progress, (2, 2))
            panel._step_pv(pv, False)
            self.assertIsNotNone(doc.preview_node.passed)
            panel._step_pv(pv, False)
            self.assertEqual(doc.displayed_node, root)
            self.assertIsNone(doc.origin().preview_move)
            panel._step_pv(pv, True)
            self.assertEqual(doc.preview_progress, (1, 2))
            self.assertEqual(doc.nodes, original)

    def test_graph_click_uses_node_id_even_without_an_evaluation(self):
        self.open_display()
        surface = pygame.Surface(CANVAS_SIZE)
        skin = Skin(language="en")
        line = tuple(replace(node, node_id=(node.node_id + 1) * 10)
                     for node in parse_standard_transcript("f5d6").mainline)
        selected = []
        skin.begin((-1, -1))
        draw_graph(surface, skin, pygame.Rect(740, 300, 448, 165), (), line, 30, selected.append)
        button = next(button for button in skin.buttons if button.key == "research-graph-20")
        self.assertTrue(skin.click(button.rect.center))
        self.assertEqual(selected, [20])

    def test_failed_native_request_keeps_choice_until_explicit_ex_switch(self):
        self.open_display()
        surface = pygame.Surface(CANVAS_SIZE)
        skin = Skin(language="en")
        for requested, expected in (("actual_discs", "actual_discs"), ("egaroucid_discs", None)):
            with self.subTest(scoring_id=requested), TemporaryDirectory() as directory:
                config = AnalysisConfig.choose("egaroucid", "master", scoring_id=requested, visible=True)
                doc = StudyDocument(initial_position(), analysis_config=config)
                runtime = RecordedRuntime()
                panel = ResearchPanel(doc, runtime, save_dir=Path(directory))
                panel.update()
                failed, = runtime.submitted
                runtime.complete(failed, status="unsupported" if requested == "actual_discs" else "bridge_missing")
                panel.update()
                self.assertEqual(doc.analysis_config, config)
                self.assertEqual(runtime.submitted, [failed])
                skin.begin((-1, -1))
                panel.draw(surface, skin, pygame.Rect(744, 286, 462, 419))
                engine = next(button for button in skin.buttons if button.key == "research-engine")
                self.assertTrue(skin.click(engine.rect.center))
                sent = runtime.submitted[-1]
                self.assertEqual((sent.profile.engine_id, sent.profile.difficulty_id, sent.scoring_id),
                                 ("ex", "master", expected))
                self.assertFalse(sent.profile.book_enabled)

    def test_master_search_time_and_book_options_reach_the_selected_engine(self):
        self.open_display()
        surface, skin = pygame.Surface(CANVAS_SIZE), Skin(language="en")
        for engine in ("ex", "egaroucid"):
            with self.subTest(engine=engine), TemporaryDirectory() as directory:
                scoring = "actual_discs" if engine == "ex" else "egaroucid_discs"
                config = AnalysisConfig.choose(engine, "master", scoring_id=scoring, visible=True)
                doc = StudyDocument(initial_position(), analysis_config=config)
                runtime = RecordedRuntime()
                panel = ResearchPanel(doc, runtime, save_dir=Path(directory))

                def click(action):
                    skin.begin((-1, -1))
                    panel.draw(surface, skin, pygame.Rect(744, 286, 462, 419))
                    button = next(button for button in skin.buttons if button.key == f"research-{action}")
                    self.assertTrue(skin.click(button.rect.center))

                short, standard, long = master_ms_options(config.profile.engine_id)
                click("master-budget")
                for budget in (long, short, standard):
                    click(f"budget-{budget}")
                    self.assertEqual(runtime.submitted[-1].profile, replace(config.profile, budget_ms=budget))
                    self.assertEqual(runtime.submitted[-1].scoring_id, scoring)
                if engine == "egaroucid":
                    click("book")
                    request = runtime.submitted[-1]
                    self.assertEqual(request.profile, replace(config.profile, book_enabled=False, book_accuracy=None))
                    self.assertEqual(request.scoring_id, scoring)

    def test_source_return_action_uses_exact_id_and_rechecks_availability(self):
        self.open_display()
        surface, skin = pygame.Surface(CANVAS_SIZE), Skin(language="en")
        source = GameSession.start(initial_position(), settings=MatchSettings(), animate=False)
        linked = StudyDocument.from_match(source)
        returned = []
        available = set()
        with TemporaryDirectory() as directory:
            def draw(doc):
                panel = ResearchPanel(doc, RecordedRuntime(), save_dir=Path(directory),
                                      can_return_to_source=available.__contains__, on_return_to_source=returned.append)
                skin.begin((-1, -1))
                panel.draw(surface, skin, pygame.Rect(744, 286, 462, 419))
                return panel, {button.key: button for button in skin.buttons}

            self.assertNotIn("research-return-source", draw(linked)[1])
            available.add(source.match_id)
            self.assertNotIn("research-return-source", draw(StudyDocument(source.initial_position))[1])
            panel, buttons = draw(linked)
            source_button = buttons["research-return-source"]
            available.clear()
            self.assertTrue(skin.click(source_button.rect.center))
            self.assertEqual(returned, [])
            self.assertEqual(panel.notice, "Source match unavailable.")
            available.add(source.match_id)
            self.assertTrue(skin.click(source_button.rect.center))
            self.assertEqual(returned, [source.match_id])

    def test_research_displays_candidate_types_proof_source_and_series_assets(self):
        self.open_display()
        surface, skin = pygame.Surface(CANVAS_SIZE), Skin(language="en")
        bounds = pygame.Rect(744, 286, 462, 419)
        asset = "sha256:" + "a" * 64
        for engine in ("ex", "egaroucid"):
            with self.subTest(engine=engine), TemporaryDirectory() as directory:
                doc = StudyDocument(initial_position(), analysis_config=AnalysisConfig.choose(engine, "master", visible=True))
                runtime = RecordedRuntime()
                panel = ResearchPanel(doc, runtime, save_dir=Path(directory))
                panel.update()
                request, = runtime.submitted
                baseline = result_for(request.position)
                first, second = baseline.candidates[:2]
                if engine == "ex":
                    candidates = (
                        ExCandidate(first.move, 4, value_kind="exact_disc_difference", scoring_id="actual_discs",
                                    depth=4, bound="exact", completeness="exact"),
                        ExCandidate(second.move, 10, value_kind="ex_points", scoring_id="ex_pt_v3_most",
                                    depth=4, bound="exact", completeness="estimated"),
                        *(ExCandidate(item.move, item.score, value_kind="ex_points", scoring_id="ex_pt_v3_most",
                                      depth=4, bound="exact", completeness="estimated")
                          for item in baseline.candidates[2:]),
                    )
                    result = replace(baseline, candidates=candidates, score=4, scoring_id="actual_discs",
                                     value_kind="terminal_line_disc_difference", completeness="estimated", depth=4,
                                     candidate_range=CandidateRange.ALL_CANDIDATES, legal_count=len(candidates))
                else:
                    runtime.verified_asset = asset
                    candidates = (
                        NativeCandidate(first.move, 4, pv=(first.move,), source="book", depth=None,
                                        bound="unreported", completeness="estimated", pv_sources=("book",)),
                        NativeCandidate(second.move, 10, depth=6, bound="lower", completeness="estimated"),
                    )
                    result = NativeResult(candidates, "egaroucid_disc_difference", Cell.BLACK, "egaroucid_discs",
                                          "search", "complete", 6, score=10, asset_id=asset, all_candidates=True)
                runtime.replies[request.job_id] = SearchReply(request, result.status, result)
                panel.update()

                def draw():
                    skin.begin((-1, -1))
                    with patch.object(skin, "text", wraps=skin.text) as lines:
                        panel.draw(surface, skin, bounds)
                    return [call.args[1] for call in lines.call_args_list]

                labels = draw()
                if engine == "ex":
                    self.assertIn("+4 discs", labels)
                    self.assertIn("+10 pt", labels)
                    self.assertIn("Exact", labels)
                    self.assertIn("Estimate", labels)
                    self.assertIn("Gap", labels)
                    self.assertTrue(any("+4 Actual discs in resolved line" in label for label in labels), labels)
                else:
                    self.assertIn("+4 discs", labels)
                    self.assertIn("≥+10 discs", labels)
                    self.assertIn("PV (Book)  D3", labels)
                    self.assertIn(f"Assets {asset}", labels)
                    search_button = next(button for button in skin.buttons if button.key == f"research-candidate-{second.move}")
                    self.assertTrue(skin.click(search_button.rect.center))
                    labels = draw()
                    self.assertTrue(any("Search · Egaroucid scoring" in label for label in labels), labels)
                    self.assertIn("Depth 6 · Lower bound · Estimate", labels)
                timeline = next(button for button in skin.buttons if button.key == "research-timeline")
                self.assertTrue(skin.click(timeline.rect.center))
                labels = draw()
                if engine == "egaroucid":
                    self.assertTrue(any(asset in label for label in labels), labels)
                else:
                    self.assertIn("No points yet", labels)

    def test_terminal_research_shows_native_margin_and_actual_margin_without_bridge(self):
        self.open_display()
        surface, skin = pygame.Surface(CANVAS_SIZE), Skin(language="en")
        board = ("..BBBBBB", "..BBBBBB", "BBBBWWWW", "BBBBBWWW", "BBWBBBWW", "BBWWBBBW", "BBWWWBBB", "BBWWWWBB")
        with TemporaryDirectory() as directory:
            runtime = SearchRuntime(bridge_path=Path(directory) / "missing.exe")
            self.addCleanup(runtime.wait_closed, 4)
            self.addCleanup(runtime.close)
            doc = StudyDocument(parse_legacy_board("\n".join(board), side_to_move=Cell.WHITE))
            panel = ResearchPanel(doc, runtime, save_dir=Path(directory))
            wait_for(panel, lambda: panel.analysis.current_reply is not None)
            self.assertEqual(panel.analysis.current_reply.result.score, -24)
            self.assertEqual(panel.analysis.selected_evaluation().result.scoring_id, "egaroucid_discs")
            for sign in ("+", "-"):
                skin.begin((-1, -1))
                with patch.object(skin, "text", wraps=skin.text) as lines:
                    panel.draw(surface, skin, pygame.Rect(744, 286, 462, 419))
                labels = [call.args[1] for call in lines.call_args_list]
                self.assertTrue(any(f"{sign}24 discs · Egaroucid" in label and "Black wins" in label
                                    for label in labels), labels)
                self.assertIn(f"Actual discs B 40 / W 20 · margin {sign}20", labels)
                panel._flip_view()

    @unittest.skipUnless(os.environ.get("REVERSI_EX_NATIVE_BRIDGE_TEST") == "1", "needs the pinned Generic build")
    def test_native_candidates_and_provenance_survive_research_save(self):
        bridge = Path("native/egaroucid_bridge/build/egaroucid-bridge-generic.exe").resolve()
        manifest_path = bridge.with_name("build-manifest.json")
        if not bridge.is_file() or not manifest_path.is_file():
            self.skipTest("Build the pinned RX10 bridge to run native research integration.")
        runtime = SearchRuntime(bridge_path=bridge)
        self.addCleanup(runtime.wait_closed, 4)
        self.addCleanup(runtime.close)
        doc = parse_standard_transcript("f5d6")
        doc.set_analysis_config(AnalysisConfig.choose("ex", "very_easy", visible=True))
        with TemporaryDirectory() as directory:
            path = Path(directory)
            panel = ResearchPanel(doc, runtime, save_dir=path)
            wait_for(panel, lambda: panel.analysis.current_reply is not None)
            self.assertEqual(panel.analysis.current_reply.result.value_kind, "ex_points")
            config = AnalysisConfig.choose("egaroucid", "easy", visible=True)
            doc.set_analysis_config(replace(config, profile=replace(config.profile, budget_ms=1000)))
            wait_for(panel, lambda: panel.analysis.current_reply is not None)
            result = panel.analysis.current_reply.result
            self.assertEqual(result.value_kind, "egaroucid_disc_difference", panel.analysis.current_reply)
            self.assertTrue(result.all_candidates)
            self.assertEqual(len(result.candidates), len(legal_moves(doc.selected_node.position)))
            self.assertTrue(all(candidate.pv_sources for candidate in result.candidates))
            actual_assets = result.asset_id
            self.assertRegex(actual_assets, r"^sha256:[0-9a-f]{64}$")
            self.assertEqual({entry.asset_id for entry in panel.analysis.evaluations}, {"builtin", actual_assets})
            panel.save()
            saved_doc = load_study(path / "study.rexstudy.json")
            loaded = ResearchPanel(saved_doc, runtime, save_dir=path)
            self.assertEqual(loaded.analysis.evaluations, panel.analysis.evaluations)
            loaded.update()
            self.assertFalse(loaded.analysis.current_pending)
            self.assertIsNone(loaded.analysis.current_reply)
            self.assertEqual(loaded.analysis.selected_evaluation().result, result)
            loaded.analysis.start_full()
            self.assertEqual(loaded.analysis.progress, (1, 3))
            wait_for(loaded, lambda: not loaded.analysis.full_pending)
            self.assertEqual(loaded.analysis.progress, (3, 3))
            self.assertEqual(loaded.analysis.issues, ())
            self.assertEqual({entry.asset_id for entry in loaded.analysis.evaluations
                              if entry.profile == saved_doc.analysis_profile}, {actual_assets})

            runtime.close()
            self.assertTrue(runtime.wait_closed(4))
            cold_runtime = SearchRuntime(bridge_path=bridge)
            self.addCleanup(cold_runtime.wait_closed, 4)
            self.addCleanup(cold_runtime.close)
            saved_doc.set_analysis_config(replace(saved_doc.analysis_config, visible=False))
            cold = ResearchPanel(saved_doc, cold_runtime, save_dir=path)
            self.assertIsNone(cold.analysis.selected_evaluation())
            retained = next(entry.result for entry in cold.analysis.evaluations if entry.asset_id == actual_assets)
            cold.analysis.start_full()
            self.assertEqual(cold.analysis.progress, (0, 3))
            wait_for(cold, lambda: not cold.analysis.full_pending)
            self.assertEqual(cold.analysis.progress, (3, 3))
            self.assertEqual(cold.analysis.issues, ())
            self.assertIs(cold.analysis.selected_evaluation().result, retained)

            master = AnalysisConfig.choose("egaroucid", "master", visible=True, scoring_id="egaroucid_discs")
            bookless = replace(master, profile=replace(master.profile, budget_ms=1000,
                                                      book_enabled=False, book_accuracy=None))
            saved_doc.set_analysis_config(bookless)
            wait_for(cold, lambda: cold.analysis.current_reply is not None)
            fresh = cold.analysis.current_reply
            self.assertEqual(fresh.request.profile, bookless.profile)
            self.assertIsNotNone(fresh.result.score if fresh.result is not None else None, fresh)
            self.assertEqual((fresh.result.asset_id, fresh.result.source), (actual_assets, "search"))
