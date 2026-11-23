from dataclasses import replace
from itertools import chain, count, repeat
import unittest
from unittest.mock import patch

from reversi_ex.ai.profiles import resolve_profile
from reversi_ex.ai.search import search_ex
from reversi_ex.domain import Cell, Victory, apply_move, count_discs, initial_position, legal_moves, resolve_turn
from reversi_ex.domain.board import opponent
from reversi_ex.storage.legacy_board import parse_legacy_board


def _reference_value(position, depth, perspective):
    """Fixed-perspective minimax over immutable domain states."""
    resolution = resolve_turn(position)
    other = opponent(perspective)
    counts = count_discs(position)
    discs = counts.black - counts.white
    if perspective is Cell.WHITE:
        discs = -discs
    if resolution.result is not None:
        value = discs if position.victory is Victory.MOST else -discs
        return value + 8192 * ((value > 0) - (value < 0))

    current = resolution.position
    moves = legal_moves(current)
    if depth:
        values = (
            _reference_value(apply_move(current, move.coordinate)[0], depth - 1, perspective)
            for move in moves
        )
        return max(values) if current.side_to_move is perspective else min(values)

    right = position.topology.width - 1
    bottom = position.topology.height - 1
    corners = [position.cell_at(square) for square in ((0, 0), (right, 0), (0, bottom), (right, bottom))]
    corner_difference = corners.count(perspective) - corners.count(other)
    mobility = len(legal_moves(position, perspective)) - len(legal_moves(position, other))
    if position.victory is Victory.LEAST:
        return -2 * discs - 18 * corner_difference + 3 * mobility
    return discs + 24 * corner_difference + 8 * mobility


class ExSearchTest(unittest.TestCase):
    def assert_legal_variations(self, position, result):
        for candidate in result.candidates:
            with self.subTest(move=candidate.move):
                self.assertEqual(candidate.pv[0], candidate.move)
                self.assertLessEqual(len(candidate.pv), result.depth)
                current = position
                for move in candidate.pv:
                    resolution = resolve_turn(current)
                    self.assertIsNone(resolution.result)
                    current, _ = apply_move(resolution.position, move)
                if len(candidate.pv) < result.depth or result.completeness == "exact":
                    self.assertIsNotNone(resolve_turn(current).result)
                if result.value_kind == "ex_points":
                    self.assertEqual(candidate.score, _reference_value(current, 0, result.perspective))
                else:
                    counts = count_discs(current)
                    difference = counts.black - counts.white
                    if result.perspective is Cell.WHITE:
                        difference = -difference
                    self.assertEqual(candidate.score, difference)

    def test_finite_depth_candidates_match_reference_including_internal_pass(self):
        opening = initial_position(width=4, height=4)
        white = parse_legacy_board(".BW.\n.BB.\n.BBB\n....", side_to_move=Cell.WHITE)
        walled_least = parse_legacy_board(
            ".BW.\n.BB.\n.BBB\n..##", side_to_move=Cell.WHITE, victory=Victory.LEAST
        )
        passed_child, _ = apply_move(white, (0, 0))
        self.assertIs(resolve_turn(passed_child).passed, Cell.BLACK)
        for position in (opening, white, walled_least):
            for depth in (1, 2, 3, 4):
                with self.subTest(side=position.side_to_move, victory=position.victory, depth=depth):
                    profile = replace(resolve_profile("ex", "normal"), level=depth, budget_ms=1500)
                    result = search_ex(position, profile)
                    expected = {
                        move.coordinate: _reference_value(
                            apply_move(position, move.coordinate)[0], depth - 1, position.side_to_move
                        )
                        for move in legal_moves(position)
                    }
                    self.assertEqual((result.status, result.depth), ("complete", depth))
                    self.assertEqual(result.value_kind, "ex_points")
                    self.assertIs(result.perspective, position.side_to_move)
                    self.assertEqual({c.move: c.score for c in result.candidates}, expected)
                    self.assertEqual(result.score, max(expected.values()))
                    self.assert_legal_variations(position, result)

    def test_exact_search_maximizes_the_objective_but_returns_raw_disc_difference(self):
        position = initial_position(width=4, height=4)
        for _ in range(8):
            current = resolve_turn(position).position
            position, _ = apply_move(current, legal_moves(current)[0].coordinate)
        for victory in Victory:
            with self.subTest(victory=victory):
                current = replace(position, victory=victory)
                side = current.side_to_move
                normalized = resolve_turn(current).position
                depth = current.stones.count(Cell.EMPTY)
                result = search_ex(current, resolve_profile("ex", "master"))
                utility = {
                    move.coordinate: _reference_value(
                        apply_move(normalized, move.coordinate)[0], depth - 1, side
                    )
                    for move in legal_moves(normalized)
                }
                expected = {}
                for coordinate, value in utility.items():
                    difference = value - 8192 * ((value > 0) - (value < 0))
                    expected[coordinate] = difference if victory is Victory.MOST else -difference
                best = max(utility.values()) if normalized.side_to_move is side else min(utility.values())
                self.assertEqual(utility[result.candidates[0].move], best)
                self.assertEqual({c.move: c.score for c in result.candidates}, expected)
                self.assertEqual(result.value_kind, "exact_disc_difference")
                self.assertEqual((result.scoring_id, result.completeness), ("actual_discs", "exact"))
                self.assert_legal_variations(current, result)

    def test_pass_keeps_original_perspective_and_terminal_with_empties_has_exact_score(self):
        profile = resolve_profile("ex", "very_easy")
        forced_pass = parse_legacy_board(".WB#\n####\n####\n####", side_to_move=Cell.WHITE)
        result = search_ex(forced_pass, profile)
        self.assertIs(result.passed, Cell.WHITE)
        self.assertIs(result.perspective, Cell.WHITE)
        self.assertEqual((result.candidates[0].move, result.score, result.depth), ((0, 0), -3, 1))
        self.assert_legal_variations(forced_pass, result)

        terminal = parse_legacy_board("B...\n.#..\n....\n....", side_to_move=Cell.WHITE, victory=Victory.LEAST)
        result = search_ex(terminal, profile)
        self.assertEqual((result.candidates, result.score, result.depth), ((), -1, 0))
        self.assertEqual((result.value_kind, result.completeness), ("terminal_disc_difference", "exact"))
        self.assertIs(resolve_turn(terminal).result.winner, Cell.WHITE)

    def test_timeout_keeps_complete_iteration_or_marks_unscored_fallback(self):
        position = initial_position()
        with patch("reversi_ex.ai.search.monotonic", return_value=0.0) as clock:
            shallow = search_ex(position, resolve_profile("ex", "very_easy"))
        self.assertEqual(shallow.depth, 1)

        clock_ticks = chain(repeat(0.0, clock.call_count + 3), repeat(1.0))
        with patch("reversi_ex.ai.search.monotonic", side_effect=clock_ticks):
            timed = search_ex(position, resolve_profile("ex", "normal"))
        self.assertEqual(timed, replace(shallow, status="timeout"))

        expired = replace(resolve_profile("ex", "normal"), budget_ms=0)
        result = search_ex(position, expired)
        self.assertEqual((result.status, result.source, result.value_kind), ("timeout", "fallback", "uncomputed"))
        self.assertIsNone(result.depth)
        self.assertIsNone(result.score)
        self.assertIn(result.candidates[0].move, [move.coordinate for move in legal_moves(position)])

    def test_cancellation_does_not_publish_an_interrupted_result(self):
        position = initial_position()
        profile = resolve_profile("ex", "normal")
        callbacks = count()
        for cancelled in (lambda: True, lambda: next(callbacks) >= 10):
            result = search_ex(position, profile, cancelled=cancelled)
            self.assertEqual((result.status, result.candidates, result.depth), ("cancelled", (), None))
            self.assertEqual(result.value_kind, "uncomputed")

    def test_8_by_8_master_returns_a_legal_ex_result(self):
        # A standard-sized late game position keeps this MASTER check bounded.
        position = parse_legacy_board(
            "WWWWWWWB\nWWWWWWWB\nWWWWWWWB\nWWWWWWWB\n"
            "WWWWWWWB\nWWWWWWWB\nWWWWWWBB\n.WBBBBBB"
        )
        result = search_ex(position, resolve_profile("ex", "master"))
        self.assertEqual((result.status, result.source, result.depth), ("complete", "search", 1))
        self.assertEqual(result.candidates[0].move, (0, 7))
        self.assert_legal_variations(position, result)
        with self.assertRaises(ValueError):
            search_ex(position, resolve_profile("egaroucid", "master"))
