"""Compare D0's native incremental search with independent leaf reconstruction."""

from dataclasses import replace
from os import environ
from pathlib import Path
from random import Random
from shutil import which
from subprocess import run
import sys
from tempfile import TemporaryDirectory
from time import monotonic
import unittest

from reversi_ex.ai.ex_core import NativeExCore
from reversi_ex.ai.pattern_native import search_pattern
from reversi_ex.ai.pattern_v6 import PatternModel, PatternState
from reversi_ex.domain import Cell, Mode, Position, Victory, apply_move, initial_position, legal_moves, resolve_turn
from reversi_ex.storage.legacy_board import parse_legacy_board


_ROOT = Path(__file__).resolve().parents[1]


def _minimax(position, depth, model):
    turn = resolve_turn(position)
    if turn.result:
        stones = position.stones
        margin = stones.count(position.side_to_move) - stones.count(3 - position.side_to_move)
        if position.victory is Victory.LEAST:
            margin = -margin
        return margin + 8192 * ((margin > 0) - (margin < 0))
    if turn.passed:
        return -_minimax(turn.position, depth, model)
    if depth == 0:
        return round(4096 * model.predict(position))
    return max(-_minimax(apply_move(position, m.coordinate)[0], depth - 1, model) for m in legal_moves(position))


class PatternSearchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        library = environ.get("REVERSI_EX_NATIVE_CORE")
        if not library:
            compiler = which("g++")
            if not compiler or not sys.platform.startswith("linux"):
                raise unittest.SkipTest("Set REVERSI_EX_NATIVE_CORE to a library built with pattern support.")
            library = Path(cls.enterClassContext(TemporaryDirectory())) / "libreversi_ex_core.so"
            run([compiler, "-std=c++20", "-O1", "-fPIC", "-shared", str(_ROOT / "native/ex_core/ex_core.cpp"),
                 "-o", str(library)], check=True, timeout=120)
        cls.core = NativeExCore(library)
        cls.model = PatternModel.load(_ROOT / "assets/experiments/exr-pattern-d0.json")

    def check_search(self, model, position, depth):
        args = self.core, model, position
        result = search_pattern(*args, depth=depth, deadline=monotonic() + 5)
        reference = search_pattern(*args, depth=depth, deadline=monotonic() + 5, rebuild=True)
        self.assertEqual((result.status, reference.status), ("complete", "complete"))
        self.assertEqual((result.root_evaluation, reference.root_evaluation),
                         (round(4096 * model.predict(position)),) * 2)
        self.assertEqual(result.candidates, reference.candidates)
        self.assertEqual(result.nodes, reference.nodes)
        turn = resolve_turn(position)
        expected = {m.coordinate: -_minimax(apply_move(turn.position, m.coordinate)[0], depth - 1, model)
                    for m in legal_moves(turn.position)} if depth else {}
        self.assertEqual(dict(result.candidates), expected)
        self.assertEqual(result.passed, turn.passed if depth else None)
        return result

    def test_both_rules_wall_separated_regions_mixed_flips_and_sibling_undo(self):
        root = parse_legacy_board(".BW.#..BW\n.BW.#..BW\nWB..#W...\n....#....\nWBB.#..WB")
        rng = Random(231)
        for rule in Victory:
            for position in (replace(root, victory=rule), initial_position(Mode.CORNER_WALLS, 7, 9, victory=rule)):
                for _ in range(3):
                    self.check_search(self.model, position, 2)
                    turn = resolve_turn(position)
                    if turn.result:
                        break
                    position = apply_move(turn.position, rng.choice(legal_moves(turn.position)).coordinate)[0]

    def test_patch_and_line_orientations_color_reversal_and_unknown_keys(self):
        p = parse_legacy_board("B.BW.\n...BW\n.BW.#\nB.WW.")
        rows = [[p.cell_at((x, y)) for x in range(5)] for y in range(4)]
        inverted = {Cell.BLACK: Cell.WHITE, Cell.WHITE: Cell.BLACK}
        # Neither the shipped majority head nor the minority head uses patches.
        # Exercise all geometry transforms and phase-specific + backoff weights.
        head = {k: ((k % 137) - 68) * 2048 for k in PatternState(p).features(Cell.BLACK)}
        model = PatternModel("synthetic-local-only", {rule: head for rule in Victory})
        result = self.check_search(model, p, 2)
        for grid in (rows[::-1], list(zip(*rows)), [r[::-1] for r in rows]):
            for swap in (False, True):
                candidate = Position.from_rows([[inverted.get(c, c) if swap else c for c in row] for row in grid],
                                               side_to_move=Cell.WHITE if swap else Cell.BLACK)
                equivalent = self.check_search(model, candidate, 2)
                self.assertEqual(result.root_evaluation, equivalent.root_evaluation)
                self.assertEqual([v for _, v in result.candidates], [v for _, v in equivalent.candidates])

    def test_pass_terminal_and_sparse_large_board(self):
        p = parse_legacy_board("BW..\n####\n....\n....", side_to_move=Cell.WHITE)
        for rule in Victory:
            passed = self.check_search(self.model, replace(p, victory=rule), 2)
            self.assertEqual(passed.passed, Cell.WHITE)
            self.check_search(self.model, parse_legacy_board("BBBB\nB#BB\nBBBB\nBBBB", victory=rule), 1)
        rows = ["." * 64 for _ in range(64)]
        rows[32] = "." * 30 + "WBWB" + "." * 30
        rows[33] = "." * 30 + "BBWW" + "." * 30
        result = self.check_search(self.model, parse_legacy_board("\n".join(rows)), 1)
        self.assertLessEqual(result.windows, 5 * 64**2)

    def test_transposed_paths_and_nearest_even_at_half_points(self):
        root = initial_position()
        paths = (((2, 3), (2, 2), (3, 2)), ((3, 2), (2, 2), (2, 3)))
        ends = []
        for path in paths:
            position = root
            for move in path:
                position = apply_move(position, move)[0]
            ends.append(position)
        self.assertEqual(*ends)
        self.check_search(self.model, root, 3)
        p = apply_move(root, (3, 2))[0]
        # This leaf's live-margin feature is -1 / 256.
        for weight, expected in ((2048, 0), (6144, -2), (-6144, 2)):
            model = PatternModel("synthetic-half", {rule: {-1: weight} for rule in Victory})
            self.assertEqual(self.check_search(model, p, 0).root_evaluation, expected)

    def test_expired_budget_keeps_no_candidate_or_static_score(self):
        result = search_pattern(self.core, self.model, initial_position(), depth=4, deadline=monotonic() - 1)
        self.assertEqual((result.status, result.root_evaluation, result.candidates), ("timeout", None, ()))
