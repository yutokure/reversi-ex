import csv
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from reversi_ex.ai.native import NativeCandidate, NativeResult
from reversi_ex.ai.profiles import ex_evaluation_asset, python_ex_profile, resolve_profile
from reversi_ex.ai.result import CandidateRange
from reversi_ex.ai.runtime import RULES_ID
from reversi_ex.ai.search import search_ex
from reversi_ex.analysis.export import export_analysis_csv
from reversi_ex.analysis.series import evaluation_series, improvements
from reversi_ex.analysis.study_analysis import NodeEvaluation
from reversi_ex.application.match import MatchSession
from reversi_ex.domain import Cell, Victory, initial_position, legal_moves
from reversi_ex.storage.legacy_board import parse_legacy_board
from reversi_ex.storage.study_records import load_study_analysis, save_study_analysis
from reversi_ex.study import StudyDocument


def _evaluation(node, profile):
    return NodeEvaluation(
        node.node_id, node.position.position_hash, profile, None, RULES_ID, "builtin",
        search_ex(node.position, profile),
    )


class ExAnalysisTest(unittest.TestCase):
    def test_wdl_has_its_own_scale_and_pv_quality_in_cache_csv_and_graph(self):
        position = parse_legacy_board(".WB#\n####\n####\n####", side_to_move=Cell.WHITE, victory=Victory.LEAST)
        document = StudyDocument(position)
        profile = resolve_profile("ex", "very_hard")
        result = search_ex(position, profile, scoring_id="wdl")
        self.assertEqual((result.value_kind, result.score, result.bound, result.completeness, result.passed),
                         ("win_draw_loss", 1, "exact", "exact", Cell.WHITE))
        self.assertEqual((result.candidate_range, result.legal_count), (CandidateRange.ALL_CANDIDATES, 1))
        used = python_ex_profile(profile) if result.backend == "ex-python-fallback" else profile
        self.assertEqual(result.asset_id, ex_evaluation_asset(used))
        entry = NodeEvaluation(0, position.position_hash, profile, "wdl", RULES_ID, result.asset_id, result)
        with TemporaryDirectory() as directory:
            cache = Path(directory) / "analysis.json"
            save_study_analysis(cache, document, (entry,))
            self.assertEqual(load_study_analysis(cache, document), (entry,))
            path = Path(directory) / "analysis.csv"
            export_analysis_csv(path, document, (entry,), view=Cell.BLACK)
            with path.open(encoding="utf-8-sig", newline="") as stream:
                rows = tuple(csv.DictReader(stream))
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(
                (row["unit"], row["value"], row["candidate_range"], row["legal_move_count"], row["pv_complete"]),
                ("wdl", "-1", CandidateRange.ALL_CANDIDATES, "1", "True"),
            )
        series, = evaluation_series(document, (entry,), view=Cell.BLACK)
        self.assertEqual((series.unit, series.points[0].value), ("wdl", -1))

    def test_native_estimates_remain_comparable_under_level_and_time_results(self):
        position = initial_position()
        session = MatchSession("native-improvement", position)
        moves = [move.coordinate for move in legal_moves(position)]
        session.submit_move(moves[1])
        study = StudyDocument.from_match(session)
        candidates = tuple(
            NativeCandidate(move, score, (move,), "search", 6, 100, "unreported", "estimated", ("search",))
            for move, score in zip(moves, (5, 1, 0, -1))
        )
        for difficulty, completeness in (("normal", "level_6"), ("master", "time_iteration")):
            with self.subTest(difficulty=difficulty):
                profile = resolve_profile("egaroucid", difficulty)
                result = NativeResult(
                    candidates, "egaroucid_disc_difference", Cell.BLACK, "egaroucid_discs",
                    "search", "complete", 6, score=5, bound="unreported", completeness=completeness,
                    asset_id="assets", mpc_percent=100, all_candidates=True,
                    comparison_depth=6, comparison_mpc_percent=100, level=profile.level,
                    search_mode=profile.search_mode,
                )
                entry = NodeEvaluation(0, position.position_hash, profile, None, RULES_ID, "assets", result)
                suggestions = improvements(study, (entry,))
                self.assertEqual(len(suggestions), 1)
                improvement, = suggestions
                self.assertEqual((improvement.difference, improvement.unit, improvement.exact), (4, "discs", False))

                for change in (
                    {"depth": 5}, {"mpc_percent": 81}, {"source": "book"}, {"bound": "exact"},
                    {"completeness": "exact"},
                ):
                    incompatible = (candidates[0], replace(candidates[1], **change), *candidates[2:])
                    entry_with_mismatch = replace(entry, result=replace(result, candidates=incompatible))
                    self.assertEqual(improvements(study, (entry_with_mismatch,)), (), change)
                for wrong_root in (replace(result, all_candidates=False), replace(result, score=4)):
                    self.assertEqual(improvements(study, (replace(entry, result=wrong_root),)), ())

    def test_csv_exports_typed_candidates_when_requested_actual_disc_root_is_uncomputed(self):
        position = parse_legacy_board(".B..\nBWW.\n....\n....", victory=Victory.LEAST)
        document = StudyDocument(position)
        profile = resolve_profile("ex", "very_easy")
        result = search_ex(position, profile, scoring_id="actual_discs")
        entry = NodeEvaluation(0, position.position_hash, profile, "actual_discs", RULES_ID, "builtin", result)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "analysis.csv"
            export_analysis_csv(path, document, (entry,))
            with path.open(encoding="utf-8-sig", newline="") as stream:
                rows = tuple(csv.DictReader(stream))
        self.assertEqual(len(rows), len(result.candidates))
        self.assertTrue(all(row["requested_scoring"] == "actual_discs" and row["rank"] for row in rows))
        self.assertEqual((rows[0]["unit"], rows[-1]["unit"], rows[-1]["value"]), ("pt", "discs", "5"))

    def test_csv_types_each_rank_and_keeps_the_unresolved_root_distinct(self):
        position = parse_legacy_board("#.###\nBW.WB\n#B###\n#####", side_to_move=Cell.WHITE)
        document = StudyDocument(position)
        node = document.selected_node
        entry = _evaluation(node, resolve_profile("ex", "very_easy"))
        entry = replace(entry, result=replace(entry.result, status="partial"))
        with TemporaryDirectory() as directory:
            path = Path(directory) / "analysis.csv"
            export_analysis_csv(path, document, (entry,), view=Cell.WHITE)
            with path.open(encoding="utf-8-sig", newline="") as stream:
                exact, shallow, root = tuple(csv.DictReader(stream))
        fields = ("rank", "move", "value", "value_kind", "unit", "bound", "completeness", "status")
        self.assertEqual(tuple(exact[field] for field in fields),
                         ("1", "c2", "-6", "exact_disc_difference", "discs", "exact", "exact", "complete"))
        self.assertEqual(tuple(shallow[field] for field in fields),
                         ("2", "b1", "-114", "ex_points", "pt", "exact", "estimated", "complete"))
        self.assertEqual(tuple(root[field] for field in fields),
                         ("", "", "-6", "terminal_line_disc_difference", "discs", "", "estimated", "partial"))
        self.assertEqual((exact["pv"], exact["pv_sources"], exact["asset_identity"]), ("c2", "search", "builtin"))

    def test_series_split_exact_and_heuristic_by_node_and_profile(self):
        position = parse_legacy_board("#.###\nBW.WB\n#B###\n#####", victory=Victory.LEAST)
        session = MatchSession("mixed-score", position)
        session.submit_move((1, 0))
        document = StudyDocument.from_match(session)
        shallow, exact_node = document.mainline[:2]
        very_easy, easy = (resolve_profile("ex", difficulty) for difficulty in ("very_easy", "easy"))
        entries = (_evaluation(shallow, very_easy), _evaluation(exact_node, very_easy), _evaluation(shallow, easy))
        series = evaluation_series(document, entries)
        self.assertEqual(
            [(series.unit, [(point.node_id, point.value) for point in series.points]) for series in series],
            [("pt", [(shallow.node_id, -214)]), ("discs", [(exact_node.node_id, 7)]),
             ("discs", [(shallow.node_id, 6)])],
        )

        # Playing the proved six-disc line at depth one cannot be compared
        # numerically with the first-ranked candidate's heuristic points.
        alternative = MatchSession("mixed-score-alternative", position)
        alternative.submit_move((2, 1))
        study = StudyDocument.from_match(alternative)
        entry = _evaluation(study.mainline[0], very_easy)
        self.assertEqual(improvements(study, (entry,)), ())
