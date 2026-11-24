"""Correctness checks for explicit next-generation EX search experiments."""

from dataclasses import replace
from json import loads
from pathlib import Path
import unittest

from reversi_ex.ai.profiles import resolve_profile
from reversi_ex.ai.result import CandidateRange
from reversi_ex.ai.search import SearchExperiment, _Entry, _Table, search_ex
from reversi_ex.domain import Cell, Victory, apply_move, resolve_turn
from reversi_ex.storage.legacy_board import parse_legacy_board
from tests.test_ex_v3 import exact_moves


class NextSearchTests(unittest.TestCase):
    def test_ground_truth_survives_ordering_with_and_without_a_collision_prone_table(self):
        fixture = Path(__file__).parent / "fixtures" / "exai" / "standard-9-empty.json"
        rows = loads(fixture.read_text())["rows"]
        profile = replace(resolve_profile("ex", "very_hard"), budget_ms=5000)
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
        profile = replace(resolve_profile("ex", "very_hard"), budget_ms=5000)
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
