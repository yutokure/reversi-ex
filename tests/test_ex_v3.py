"""Acceptance regressions for scoped EX results and endgame proofs."""

from functools import cache
from json import loads
from pathlib import Path
from time import monotonic
import unittest
from unittest.mock import patch

from reversi_ex.ai.profiles import resolve_profile
from reversi_ex.ai.result import CandidateRange
from reversi_ex.ai.search import _Entry, _Search, _Table, search_ex
from reversi_ex.domain import Cell, Victory, apply_move, initial_position, legal_moves, resolve_turn
from reversi_ex.storage.legacy_board import parse_legacy_board


def exact_moves(position):
    @cache
    def value(board):
        turn = resolve_turn(board)
        if turn.result is not None:
            counts = turn.result.counts
            discs = counts.black - counts.white
            if (board.side_to_move is Cell.WHITE) != (board.victory is Victory.LEAST):
                discs = -discs
            return discs
        if turn.passed is not None:
            return -value(turn.position)
        return max(-value(apply_move(board, move.coordinate)[0]) for move in legal_moves(board))

    current = resolve_turn(position).position
    return {move.coordinate: -value(apply_move(current, move.coordinate)[0]) for move in legal_moves(current)}


class CommonExTest(unittest.TestCase):
    def test_nine_empty_very_hard_proves_two_disc_win_in_both_purposes(self):
        path = Path(__file__).parent / "fixtures" / "exai" / "standard-9-empty.json"
        position = parse_legacy_board("\n".join(loads(path.read_text())["rows"]), side_to_move=Cell.WHITE)
        expected = {(5, 2): 2, (2, 7): 0, (7, 7): 2}
        self.assertEqual(exact_moves(position), expected)
        for purpose in CandidateRange:
            result = search_ex(position, resolve_profile("ex", "very_hard"), candidate_range=purpose)
            self.assertEqual((result.value_kind, result.score, result.completeness, result.legal_count),
                             ("exact_disc_difference", 2, "exact", 3))
            self.assertEqual(result.candidate_range, purpose)
            self.assertIn(result.candidates[0].move, ((5, 2), (7, 7)))
            if purpose is CandidateRange.ALL_CANDIDATES:
                self.assertEqual({candidate.move: candidate.score for candidate in result.candidates}, expected)
            else:
                self.assertEqual(len(result.candidates), 1)

    def test_fixed_depth_best_value_matches_candidates_with_or_without_table(self):
        board = ".BW..\n.BB..\n.BBB#\n.#...\n.....\n#....\n##.##"
        for victory in Victory:
            position = parse_legacy_board(board, side_to_move=Cell.WHITE, victory=victory)
            for table_limit in (0, 1, None):
                kwargs = {"fixed_depth": 3, "table_limit": table_limit}
                profile = resolve_profile("ex", "very_hard")
                ranked = search_ex(position, profile, **kwargs)
                choice = search_ex(position, profile, candidate_range=CandidateRange.BEST_MOVE, **kwargs)
                self.assertEqual(choice.score, ranked.score)
                self.assertEqual(choice.value_kind, ranked.value_kind)
                self.assertIn(choice.candidates[0].move,
                              {candidate.move for candidate in ranked.candidates if candidate.score == ranked.score})

    def test_table_hash_collision_compares_full_state_and_replaces(self):
        low = (1, 0, Cell.BLACK)
        high = (1 << 61, 0, Cell.BLACK)
        self.assertEqual(hash(low), hash(high))
        table = _Table(1)
        first = _Entry(low, 3, -2, 2, "exact", False, False, 0)
        second = _Entry(high, 3, 4, 8, "lower", False, False, 1)
        table.put(first)
        self.assertIsNone(table.get(high))
        table.generation = 1
        table.put(second)
        self.assertIsNone(table.get(low))
        self.assertEqual(table.get(high), second)
        self.assertEqual((table.used, table.replacements), (1, 1))

    def test_wdl_remains_the_applied_proof_if_disc_search_times_out(self):
        path = Path(__file__).parent / "fixtures" / "exai" / "standard-9-empty.json"
        position = parse_legacy_board("\n".join(loads(path.read_text())["rows"]), side_to_move=Cell.WHITE)
        checkpoints = []
        clock = 0.0

        def publish(_stamp, result):
            nonlocal clock
            checkpoints.append(result)
            if result.value_kind == "win_draw_loss":
                clock = 3.0

        with (patch("reversi_ex.ai.search._endgame_scale", return_value="wdl"),
              patch("reversi_ex.ai.search.monotonic", side_effect=lambda: clock)):
            result = search_ex(position, resolve_profile("ex", "very_hard"), on_checkpoint=publish,
                               candidate_range=CandidateRange.BEST_MOVE)
        self.assertEqual((result.status, result.value_kind, result.score, result.completeness),
                         ("timeout", "win_draw_loss", 1, "exact"))
        self.assertEqual(result.candidates, checkpoints[-1].candidates)
        self.assertIn(result.candidates[0].move, ((5, 2), (7, 7)))

    def test_wdl_request_on_64_by_64_is_bounded(self):
        position = parse_legacy_board("\n".join(["BW.#" * 16, "#" * 64] * 32))
        profile = resolve_profile("ex", "very_hard")
        started = monotonic()
        result = search_ex(position, profile, scoring_id="wdl",
                           candidate_range=CandidateRange.BEST_MOVE, deadline=started + 0.05)
        self.assertLess(monotonic() - started, 0.3)
        self.assertEqual(result.scoring_id, "wdl")
        self.assertIsNone(result.score)
        self.assertIn(result.candidates[0].move, {move.coordinate for move in legal_moves(position)})

    def test_explicit_wdl_request_does_not_bypass_easy_depth(self):
        position = parse_legacy_board("..BW\n.WBW\n.BB.\n..BW")
        profile = resolve_profile("ex", "easy")
        result = search_ex(position, profile, scoring_id="wdl")
        self.assertEqual((result.status, result.value_kind, result.score, result.depth),
                         ("incomplete", "uncomputed", None, profile.level))

    def test_expired_speculative_solve_returns_to_regular_deepening(self):
        original_root = _Search.root
        tried_depths = []
        clock = 0.0

        def root(search, moves, side, other, depth, purpose, previous):
            nonlocal clock
            tried_depths.append(depth)
            if depth == 60:
                clock = 0.35
                search.check_stop()
            return original_root(search, moves, side, other, depth, purpose, previous)

        def publish(_stamp, result):
            nonlocal clock
            if result.depth == 2:
                clock = 3.0

        with (patch("reversi_ex.ai.search._endgame_scale", return_value="actual_discs"),
              patch("reversi_ex.ai.search.monotonic", side_effect=lambda: clock),
              patch.object(_Search, "root", root)):
            result = search_ex(initial_position(), resolve_profile("ex", "very_hard"), on_checkpoint=publish)
        self.assertEqual((result.status, result.depth), ("timeout", 2))
        self.assertEqual(tried_depths, [1, 60, 2, 3])
