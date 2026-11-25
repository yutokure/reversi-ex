"""Correctness checks for explicit next-generation EX search experiments."""

from dataclasses import replace
from json import loads
from pathlib import Path
import unittest
from unittest.mock import patch

from reversi_ex.ai.profiles import python_ex_profile, resolve_profile
from reversi_ex.ai.result import CandidateRange
from reversi_ex.ai.search import SearchExperiment, SearchMetrics, _Entry, _Search, _Table, search_ex
from reversi_ex.domain import Cell, Victory, apply_move, initial_position, resolve_turn
from reversi_ex.storage.legacy_board import parse_legacy_board
from tests.test_ex_v3 import exact_moves


class NextSearchTests(unittest.TestCase):
    def test_ground_truth_survives_ordering_with_and_without_a_collision_prone_table(self):
        fixture = Path(__file__).parent / "fixtures" / "exai" / "standard-9-empty.json"
        rows = loads(fixture.read_text())["rows"]
        profile = replace(python_ex_profile(resolve_profile("ex", "very_hard")), budget_ms=5000)
        for victory in Victory:
            position = parse_legacy_board("\n".join(rows), side_to_move=Cell.WHITE, victory=victory)
            utilities = exact_moves(position)
            sign = -1 if victory is Victory.LEAST else 1
            for purpose in CandidateRange:
                for capacity in (0, 1, None):
                    with self.subTest(victory=victory, purpose=purpose, capacity=capacity):
                        result = search_ex(
                            position, profile, fixed_depth=9, table_limit=capacity, candidate_range=purpose,
                            experiment=SearchExperiment(adaptive_ordering=True, depth_preferred_tt=True),
                        )
                        self.assertEqual(result.value_kind, "exact_disc_difference")
                        self.assertEqual(result.score, sign * max(utilities.values()))
                        for candidate in result.candidates:
                            self.assertEqual(candidate.score, sign * utilities[candidate.move])
                            board = position
                            for move in candidate.pv:
                                board = apply_move(resolve_turn(board).position, move)[0]
                            if candidate.pv_complete:
                                self.assertIsNotNone(resolve_turn(board).result)

    def test_fixed_depth_values_agree_on_irregular_rectangular_positions(self):
        board = ".BW...\n.BB...\n.BBB.#\n..W..W\n..WW.B\n.##..B\n.##.##"
        profile = replace(python_ex_profile(resolve_profile("ex", "very_hard")), budget_ms=5000)
        for victory in Victory:
            position = parse_legacy_board(board, side_to_move=Cell.WHITE, victory=victory)
            expected = search_ex(position, profile, fixed_depth=5, table_limit=0)
            for purpose in CandidateRange:
                with self.subTest(victory=victory, purpose=purpose):
                    result = search_ex(
                        position, profile, fixed_depth=5, table_limit=1, candidate_range=purpose,
                        experiment=SearchExperiment(adaptive_ordering=True, depth_preferred_tt=True),
                    )
                    self.assertEqual((result.depth, result.score), (5, expected.score))
                    scores = {candidate.move: candidate.score for candidate in expected.candidates}
                    self.assertEqual(result.score, scores[result.candidates[0].move])
                    if purpose is CandidateRange.ALL_CANDIDATES:
                        self.assertEqual({candidate.move: candidate.score for candidate in result.candidates}, scores)

    def test_depth_preference_protects_exact_values_but_ages_old_entries(self):
        old_key, new_key = (1, 0, Cell.BLACK), (1 << 61, 0, Cell.BLACK)
        self.assertEqual(hash(old_key), hash(new_key))
        table = _Table(1, depth_preferred=True)
        exact = _Entry(old_key, 4, 21, 2, "exact", False, False, 0)
        table.put(exact)
        table.generation = 1
        table.put(_Entry(old_key, 4, 23, 2, "lower", False, False, 1))
        table.put(_Entry(new_key, 2, 1, 3, "upper", False, False, 1))
        self.assertIsNone(table.get(new_key))
        self.assertEqual(table.get(old_key), exact)
        table.generation = 3
        recent = _Entry(new_key, 2, 1, 3, "upper", False, False, 3)
        table.put(recent)
        self.assertIsNone(table.get(old_key))
        self.assertEqual(table.get(new_key), recent)

    def test_aspiration_failures_retry_at_the_same_depth_before_publication(self):
        position = initial_position()
        profile = python_ex_profile(resolve_profile("ex", "very_hard"))
        kwargs = {"fixed_depth": 4, "candidate_range": CandidateRange.BEST_MOVE}
        expected = search_ex(position, profile, **kwargs)
        original = _Search.root
        for fail_high in (False, True):
            with self.subTest(fail_high=fail_high):
                calls, publications = [], []

                def root(search, moves, side, other, depth, purpose, previous, *, window=None):
                    calls.append((depth, window))
                    lines, order, solved = original(search, moves, side, other, depth, purpose, previous, window=window)
                    if window is not None:
                        bound = window[1] if fail_high else window[0]
                        return [lines[0]._replace(utility=bound)], order, solved
                    return lines, order, solved

                metrics = SearchMetrics()
                with patch.object(_Search, "root", root):
                    result = search_ex(
                        position, profile, **kwargs, metrics=metrics,
                        experiment=SearchExperiment(aspiration_window=True),
                        on_checkpoint=lambda _stamp, checkpoint: publications.append(checkpoint.depth),
                    )
                self.assertEqual((result.depth, result.score), (expected.depth, expected.score))
                self.assertEqual(publications, [1, 2, 3, 4])
                self.assertIsNotNone(calls[-2][1])
                self.assertEqual(calls[-1], (4, None))
                self.assertEqual((metrics.aspiration_attempts, metrics.aspiration_fail_low,
                                  metrics.aspiration_fail_high), (1, int(not fail_high), int(fail_high)))

    def test_aspiration_timeout_during_research_keeps_last_completed_depth(self):
        position = initial_position()
        profile = python_ex_profile(resolve_profile("ex", "very_hard"))
        original = _Search.root
        clock = 0.0

        def root(search, moves, side, other, depth, purpose, previous, *, window=None):
            nonlocal clock
            lines, order, solved = original(search, moves, side, other, depth, purpose, previous, window=window)
            if window is not None:
                clock = 3.0
                return [lines[0]._replace(utility=window[0])], order, solved
            return lines, order, solved

        with (patch.object(_Search, "root", root),
              patch("reversi_ex.ai.search.monotonic", side_effect=lambda: clock)):
            result = search_ex(
                position, profile, fixed_depth=4, candidate_range=CandidateRange.BEST_MOVE,
                experiment=SearchExperiment(aspiration_window=True),
            )
        self.assertEqual((result.status, result.depth), ("timeout", 3))

    def test_time_based_depth_option_does_not_extend_lower_difficulty_caps(self):
        position = initial_position()
        profile = resolve_profile("ex", "hard")
        result = search_ex(position, profile, experiment=SearchExperiment(budget_depth=True))
        self.assertEqual((result.status, result.depth), ("complete", profile.level))

    def test_time_based_depth_option_can_cross_very_hard_cap_before_deadline(self):
        position = initial_position()
        profile = python_ex_profile(resolve_profile("ex", "very_hard"))
        original = _Search.root
        clock = 0.0

        def root(search, moves, side, other, depth, purpose, previous):
            return original(search, moves, side, other, 1, purpose, previous)

        def publish(_stamp, result):
            nonlocal clock
            if result.depth >= 13:
                clock = 3.0

        with (patch.object(_Search, "root", root),
              patch("reversi_ex.ai.search.monotonic", side_effect=lambda: clock)):
            result = search_ex(position, profile, on_checkpoint=publish, experiment=SearchExperiment(budget_depth=True))
        self.assertEqual((result.status, result.depth), ("timeout", 13))

    def test_dedicated_endgame_handles_passes_and_inactive_empty_regions(self):
        terrain = "#BW.#BW.##W..#".ljust(64, "#") + ("\n" + "#" * 64) * 63
        profile = python_ex_profile(resolve_profile("ex", "very_hard"))
        for victory in Victory:
            for turn in (Cell.BLACK, Cell.WHITE):
                position = parse_legacy_board(terrain, victory=victory, side_to_move=turn)
                utilities = exact_moves(position)
                sign = (-1 if victory is Victory.LEAST else 1) * (-1 if turn is Cell.WHITE else 1)
                for scoring in ("actual_discs", "wdl"):
                    with self.subTest(victory=victory, turn=turn, scoring=scoring):
                        metrics = SearchMetrics()
                        result = search_ex(
                            position, profile, scoring_id=scoring, metrics=metrics,
                            experiment=SearchExperiment(endgame_solver=True),
                        )
                        if scoring == "wdl":
                            turn_sign = -1 if turn is Cell.WHITE else 1
                            scores = {move: turn_sign * ((value > 0) - (value < 0))
                                      for move, value in utilities.items()}
                        else:
                            scores = {move: sign * value for move, value in utilities.items()}
                        self.assertEqual((result.scoring_id, result.completeness), (scoring, "exact"))
                        self.assertEqual(result.passed, Cell.WHITE if turn is Cell.WHITE else None)
                        self.assertEqual({candidate.move: candidate.score for candidate in result.candidates}, scores)
                        self.assertGreater(metrics.endgame_nodes, 0)
                        for candidate in result.candidates:
                            board = position
                            for move in candidate.pv:
                                board = apply_move(resolve_turn(board).position, move)[0]
                            self.assertIsNotNone(resolve_turn(board).result)

    def test_dedicated_endgame_matches_the_independent_full_candidate_reference(self):
        fixture = Path(__file__).parent / "fixtures" / "exai" / "standard-9-empty.json"
        rows = loads(fixture.read_text())["rows"]
        for victory in Victory:
            position = parse_legacy_board("\n".join(rows), side_to_move=Cell.WHITE, victory=victory)
            utilities = exact_moves(position)
            sign = -1 if victory is Victory.LEAST else 1
            for limit in (0, 1, None):
                with self.subTest(victory=victory, limit=limit):
                    result = search_ex(
                        position, python_ex_profile(resolve_profile("ex", "very_hard")),
                        scoring_id="actual_discs", table_limit=limit,
                        experiment=SearchExperiment(endgame_solver=True),
                    )
                    self.assertEqual((result.value_kind, result.score, result.completeness),
                                     ("exact_disc_difference", sign * max(utilities.values()), "exact"))
                    self.assertEqual({candidate.move: candidate.score for candidate in result.candidates},
                                     {move: sign * value for move, value in utilities.items()})

    def test_anchor_stability_can_cut_wdl_scouts_with_disconnected_regions(self):
        rows = ["#BW." * 5 + "#WB." * 4, "#" * 64, "#B" * 31, "#" * 64]
        text = "\n".join(row.ljust(64, "#") for row in rows)
        profile = python_ex_profile(resolve_profile("ex", "very_hard"))
        for victory in Victory:
            with self.subTest(victory=victory):
                board = parse_legacy_board(text, victory=victory)
                metrics = SearchMetrics()
                result = search_ex(
                    board, profile, scoring_id="wdl", metrics=metrics, candidate_range=CandidateRange.BEST_MOVE,
                    experiment=SearchExperiment(endgame_solver=True),
                )
                self.assertEqual((result.value_kind, result.completeness), ("win_draw_loss", "exact"))
                self.assertEqual(result.score, 1 if victory is Victory.MOST else -1)
                self.assertGreater(metrics.endgame_stable_cutoffs, 0)

    def test_wide_root_ordering_keeps_all_candidates_and_does_not_change_fixed_depth_values(self):
        text = "\n".join(["BW.#" * 16, "#" * 64] * 8)
        profile = python_ex_profile(resolve_profile("ex", "very_hard"))
        option = SearchExperiment(wide_root_ordering=True, late_move_reductions=True)
        for victory in Victory:
            board = parse_legacy_board(text, victory=victory)
            baseline = search_ex(board, profile, fixed_depth=1)
            for purpose in CandidateRange:
                with self.subTest(victory=victory, purpose=purpose):
                    metrics = SearchMetrics()
                    result = search_ex(board, profile, fixed_depth=1, candidate_range=purpose,
                                       experiment=option, metrics=metrics)
                    self.assertEqual((result.depth, result.legal_count, result.score),
                                     (1, 128, baseline.score))
                    self.assertFalse(result.selective)
                    self.assertEqual(metrics.lmr_trials, 0)
                    if purpose is CandidateRange.BEST_MOVE:
                        self.assertEqual(metrics.wide_root_orderings, 1)
                        self.assertEqual(len(result.candidates), 1)
                    else:
                        self.assertEqual(metrics.wide_root_orderings, 0)
                        self.assertEqual(result.candidates, baseline.candidates)

    def test_reduced_search_disables_proofs_and_fixed_depth_search_keeps_its_semantics(self):
        fixture = Path(__file__).parent / "fixtures" / "exai" / "tuning.json"
        record = next(case for case in loads(fixture.read_text()) if case["id"] == "tuning-standard-mid-most-mid-1")
        position = parse_legacy_board("\n".join(record["rows"]), side_to_move=Cell[record["turn"].upper()])
        profile = python_ex_profile(resolve_profile("ex", "very_hard"))
        purpose = CandidateRange.BEST_MOVE
        experiment = SearchExperiment(late_move_reductions=True)
        metrics = SearchMetrics()
        published = []

        def publish(_stamp, result):
            published.append(result)

        with patch("reversi_ex.ai.search.monotonic", return_value=0):
            result = search_ex(position, profile, candidate_range=purpose, experiment=experiment,
                               metrics=metrics, cancelled=lambda: bool(published and published[-1].depth == 7),
                               retain_completed_on_cancel=True, on_checkpoint=publish)
        self.assertEqual(result.depth, 7)
        self.assertGreater(metrics.lmr_cuts, 0)
        self.assertTrue(result.selective)
        self.assertEqual((result.completeness, result.bound), ("estimated", None))
        self.assertEqual((result.candidates[0].completeness, result.candidates[0].bound), ("estimated", None))

        metrics = SearchMetrics()
        expected = search_ex(position, profile, fixed_depth=5, candidate_range=purpose)
        fixed = search_ex(position, profile, fixed_depth=5, candidate_range=purpose,
                          experiment=experiment, metrics=metrics)
        self.assertEqual(metrics.lmr_trials, 0)
        self.assertEqual((fixed.search_policy, fixed.search_revision), ("ex-python-research", None))
        self.assertEqual(fixed, replace(expected, search_policy=fixed.search_policy, search_revision=None))
