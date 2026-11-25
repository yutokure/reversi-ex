from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from reversi_ex.ai.profiles import ex_evaluation_asset, python_ex_profile, resolve_profile, set_ex_experiment
from reversi_ex.ai.runtime import RULES_ID
from reversi_ex.ai.search import search_ex
from reversi_ex.analysis.series import candidate_evaluation, legal_candidates
from reversi_ex.analysis.study_analysis import NodeEvaluation
from reversi_ex.application.configuration import AnalysisConfig
from reversi_ex.application.match import MatchSession
from reversi_ex.domain import Cell, Victory, initial_position, legal_moves
from reversi_ex.storage.legacy_board import parse_legacy_board
from reversi_ex.storage.study_records import load_study, load_study_analysis, save_study, save_study_analysis
from reversi_ex.study import StudyDocument


class StudyRecordsTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.path = Path(directory) / "研究.rexstudy.json"

    def test_standard_match_and_branch_round_trip_preserve_effective_settings(self):
        session = MatchSession("standard", initial_position())
        while session.latest.result is None:
            session.submit_move(legal_moves(session.latest.position)[0].coordinate)
        recorded_history = session.history
        config = AnalysisConfig.choose("ex", "master", visible=True, scoring_id="ex_points")
        document = StudyDocument.from_match(session, name="八×八の検討", analysis_config=config)
        document.set_analysis_config(replace(config, profile=replace(
            resolve_profile("egaroucid", "master"), budget_ms=2750, engine_version="retained-version",
        ), scoring_id="egaroucid_discs"))

        mainline_move = document.mainline[1].move
        root = document.select_node(0)
        alternative = next(move.coordinate for move in legal_moves(root.position) if move.coordinate != mainline_move)
        document.set_annotation("元の棋譜")
        document.preview_move(alternative)
        first_branch = document.create_branch()
        document.set_annotation("候補を比較\n別の手順")
        document.preview_move(legal_moves(first_branch.position)[0].coordinate)
        branch = document.create_branch()
        document.preview_move(legal_moves(branch.position)[0].coordinate)
        save_study(self.path, document)

        restored = load_study(self.path)

        self.assertEqual(restored.document_id, document.document_id)
        self.assertEqual(restored.source_match_id, session.match_id)
        self.assertEqual(restored.name, document.name)
        self.assertEqual(restored.initial_position, session.initial_position)
        self.assertEqual(restored.nodes, document.nodes)
        self.assertEqual(restored.selected_node, branch)
        self.assertEqual(restored.analysis_config, document.analysis_config)
        self.assertEqual(restored.analysis_profile.fingerprint, document.analysis_profile.fingerprint)
        self.assertEqual(restored.analysis_revision, 1)
        self.assertIsNone(restored.preview_position)
        self.assertEqual(restored.return_to_mainline().annotation, "元の棋譜")
        self.assertEqual(restored.select_node(first_branch.node_id).annotation, "候補を比較\n別の手順")
        self.assertEqual(session.history, recorded_history)

    def test_opening_pass_walls_and_terminal_branch_round_trip(self):
        position = parse_legacy_board(".WB#\n####\n####\n####", side_to_move=Cell.WHITE, victory=Victory.LEAST)
        session = MatchSession("walled", position)
        document = StudyDocument.from_match(session)
        self.assertIs(document.mainline[-1].passed, Cell.WHITE)
        document.preview_move((0, 0))
        terminal = document.create_branch()
        self.assertIs(terminal.result.winner, Cell.WHITE)
        save_study(self.path, document)

        restored = load_study(self.path)

        self.assertEqual(restored.nodes, document.nodes)
        self.assertEqual(restored.selected_node, terminal)
        self.assertEqual(restored.initial_position, position)

    def test_terminal_standalone_study_round_trip(self):
        terminal = parse_legacy_board("B...\n....\n....\n....")
        document = StudyDocument(terminal)
        save_study(self.path, document)

        restored = load_study(self.path)

        self.assertIsNone(restored.source_match_id)
        self.assertEqual(restored.mainline, document.mainline)
        self.assertIs(restored.selected_node.result.winner, Cell.BLACK)

    def test_rejects_corrupt_positions_settings_history_and_tree(self):
        position = parse_legacy_board(".WB#\n####\n####\n####", side_to_move=Cell.WHITE)
        session = MatchSession("walled", position)
        session.submit_move((0, 0))
        document = StudyDocument.from_match(session)
        document.select_node(1)
        document.preview_move((0, 0))
        document.create_branch()
        save_study(self.path, document)
        valid = json.loads(self.path.read_text(encoding="utf-8"))
        invalid = (
            (("schema_version",), 2),
            (("type",), "match"),
            (("rules_id",), "unknown"),
            (("initial_position", "board"), ".QW#\n####\n####\n####"),
            (("initial_position", "board"), ".WB#\n###\n####\n####"),
            (("initial_position", "board"), ".WBx\n####\n####\n####"),
            (("initial_position", "side_to_move"), "empty"),
            (("mainline",), valid["mainline"][1:]),
            (("mainline",), valid["mainline"][:-1]),
            (("mainline", 0, "color"), "black"),
            (("mainline", 1, "move"), [False, 0]),
            (("mainline", 1, "move"), [3, 0]),
            (("branches", 0, "parent_id"), document.selected_node.node_id),
            (("branches", 0, "parent_id"), document.mainline[-1].node_id),
            (("branches", 0, "move"), [3, 0]),
            (("annotations",), [{"node_id": 100, "text": "unknown"}]),
            (("selected_node_id",), False),
            (("analysis", "visible"), 1),
            (("analysis", "profile", "engine_id"), "auto"),
            (("analysis", "profile", "budget_ms"), 0),
            (("analysis", "profile", "budget_ms"), 999),
        )
        for keys, replacement in invalid:
            with self.subTest(keys=keys, replacement=replacement):
                value = deepcopy(valid)
                parent = value
                for key in keys[:-1]:
                    parent = parent[key]
                parent[keys[-1]] = replacement
                self.path.write_text(json.dumps(value), encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_study(self.path)

    def test_failed_atomic_replace_keeps_previous_study(self):
        document = StudyDocument(initial_position(), name="以前の研究")
        save_study(self.path, document)
        saved = self.path.read_bytes()
        document.name = "新しい名前"

        with patch("os.replace", side_effect=OSError("disk unavailable")):
            with self.assertRaisesRegex(OSError, "disk unavailable"):
                save_study(self.path, document)

        self.assertEqual(self.path.read_bytes(), saved)
        self.assertEqual(load_study(self.path).name, "以前の研究")

    def test_failed_cache_replace_leaves_tree_and_previous_cache_available_for_retry(self):
        config = AnalysisConfig.choose("ex", "very_easy", visible=True)
        document = StudyDocument(initial_position(), analysis_config=config)
        node = document.selected_node
        evaluated = search_ex(node.position, config.profile)
        entry = NodeEvaluation(node.node_id, node.position.position_hash, config.profile,
                               None, RULES_ID, "builtin", evaluated)
        cache_path = self.path.with_suffix(".analysis.json")
        save_study_analysis(cache_path, document, (entry,))
        document.preview_move(legal_moves(node.position)[0].coordinate)
        document.create_branch()
        document.set_annotation("解析とは別の分岐メモ")
        save_study(self.path, document)

        with patch("reversi_ex.storage.json_files.os.replace", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                save_study_analysis(cache_path, document, ())
        loaded = load_study(self.path)
        self.assertEqual(loaded.nodes, document.nodes)
        self.assertEqual(loaded.selected_node.annotation, "解析とは別の分岐メモ")
        self.assertEqual(load_study_analysis(cache_path, loaded), (entry,))
        saved_tree = self.path.read_bytes()
        save_study_analysis(cache_path, loaded, ())
        self.assertEqual(load_study_analysis(cache_path, loaded), ())
        self.assertEqual(self.path.read_bytes(), saved_tree)

    def test_mixed_ex_scores_round_trip_and_legacy_v1_cache_remains_readable(self):
        profile = resolve_profile("ex", "very_easy")
        document = StudyDocument(parse_legacy_board("#.###\nBW.WB\n#B###\n#####"))
        node = document.selected_node
        result = search_ex(node.position, profile)
        entry = NodeEvaluation(node.node_id, node.position.position_hash, profile, None, RULES_ID, "builtin", result)
        path = self.path.with_suffix(".analysis.json")
        save_study_analysis(path, document, (entry,))
        self.assertEqual(load_study_analysis(path, document), (entry,))

        legacy = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(legacy["schema_version"], 1)
        for typed in ("value_kind", "scoring_id", "depth", "bound", "completeness"):
            for candidate in legacy["evaluations"][0]["result"]["candidates"]:
                del candidate[typed]
        saved = legacy["evaluations"][0]["result"]
        saved.update(value_kind="ex_points", scoring_id="ex_pt_v2_most", score=8198, bound="exact")
        saved["candidates"][0]["score"] = 8198
        path.write_text(json.dumps(legacy), encoding="utf-8")
        restored, = load_study_analysis(path, document)
        migrated = restored.result
        self.assertEqual((migrated.score, migrated.value_kind, migrated.bound),
                         (6, "terminal_line_disc_difference", None))
        exact_line, heuristic = (candidate_evaluation(migrated, candidate) for candidate in migrated.candidates)
        self.assertEqual((exact_line.score, exact_line.unit, exact_line.completeness), (6, "discs", "estimated"))
        self.assertEqual((heuristic.score, heuristic.value_kind, heuristic.scoring_id), (114, "ex_points", "ex_pt_v2_most"))

    def test_learned_ex_study_retains_version_scale_asset_and_backend(self):
        document = StudyDocument(initial_position())
        selected = document.selected_node
        standard = python_ex_profile(resolve_profile("ex", "very_hard"))
        trial = set_ex_experiment(standard, True)
        entries = tuple(
            NodeEvaluation(selected.node_id, selected.position.position_hash, profile, None, RULES_ID,
                           ex_evaluation_asset(profile), search_ex(selected.position, profile, fixed_depth=1))
            for profile in (standard, trial)
        )
        path = self.path.with_suffix(".analysis.json")
        save_study_analysis(path, document, entries)
        regular, experimental = load_study_analysis(path, document)
        self.assertEqual((regular, experimental), entries)
        self.assertNotEqual(regular.key, experimental.key)
        self.assertEqual((regular.result.scoring_id, experimental.result.scoring_id),
                         ("ex_pt_v3_most", "ex_pt_v5_most"))
        self.assertEqual(experimental.result.backend, "ex-python")
        self.assertEqual(experimental.result.asset_id, ex_evaluation_asset(trial))

    def test_legacy_mixed_zero_is_a_draw_only_when_the_saved_pv_proves_it(self):
        profile = resolve_profile("ex", "very_easy")
        position = parse_legacy_board("#.####WW\nBW.WB#WW\n#B####WW\n########")
        document = StudyDocument(position)
        result = search_ex(position, profile)
        entry = NodeEvaluation(0, position.position_hash, profile, None, RULES_ID, "builtin", result)
        path = self.path.with_suffix(".analysis.json")
        save_study_analysis(path, document, (entry,))
        legacy = json.loads(path.read_text(encoding="utf-8"))
        saved = legacy["evaluations"][0]["result"]
        saved["candidates"] = [
            {key: candidate[key] for key in ("move", "score", "pv")} for candidate in saved["candidates"]
        ]

        def restore():
            path.write_text(json.dumps(legacy), encoding="utf-8")
            return load_study_analysis(path, document)[0].result

        migrated = restore()
        points, draw = (candidate_evaluation(migrated, candidate) for candidate in migrated.candidates)
        self.assertEqual((points.score, points.unit, points.bound), (0, "pt", "exact"))
        self.assertEqual(
            (draw.score, draw.value_kind, draw.scoring_id, draw.bound),
            (0, "terminal_line_disc_difference", "actual_discs", None),
        )

        # The equally ranked line can also be the stored representative zero.
        saved["candidates"].reverse()
        migrated = restore()
        self.assertEqual((migrated.value_kind, migrated.score, migrated.bound),
                         ("terminal_line_disc_difference", 0, None))
        saved["candidates"][0]["pv"] = []
        migrated = restore()
        uncertain = candidate_evaluation(migrated, migrated.candidates[0])
        self.assertEqual((uncertain.value_kind, uncertain.bound, migrated.bound), ("ex_points", None, None))
        saved["candidates"][0]["pv"] = [[1, 0]]
        with self.assertRaisesRegex(ValueError, "Invalid candidates or principal variation"):
            restore()

    def test_actual_disc_cache_retains_candidates_without_fabricating_a_root_score(self):
        profile = resolve_profile("ex", "very_easy")
        position = parse_legacy_board(".B..\nBWW.\n....\n....", victory=Victory.LEAST)
        document = StudyDocument(position)
        result = search_ex(position, profile, scoring_id="actual_discs")
        entry = NodeEvaluation(0, position.position_hash, profile, "actual_discs", RULES_ID, "builtin", result)
        path = self.path.with_suffix(".analysis.json")
        self.assertIsNone(result.score)
        self.assertEqual(legal_candidates(position, result), result.candidates)
        self.assertTrue(result.candidates)
        save_study_analysis(path, document, (entry,))
        self.assertEqual(load_study_analysis(path, document), (entry,))

        old_position = replace(position, victory=Victory.MOST)
        old_document = StudyDocument(old_position)
        old_result = search_ex(old_position, profile)
        self.assertEqual((old_result.status, old_result.value_kind), ("complete", "terminal_line_disc_difference"))
        old_entry = replace(entry, position_hash=old_position.position_hash, result=old_result)
        save_study_analysis(path, old_document, (old_entry,))
        restored, = load_study_analysis(path, old_document)
        self.assertEqual(restored.result, replace(old_result, status="incomplete"))
