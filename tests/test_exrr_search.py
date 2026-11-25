"""Wide-word scans must stop at board boundaries, walls and gaps in an opponent run."""

from random import Random
import unittest

from reversi_ex.ai.ex_core import available_core
from reversi_ex.domain import Cell, Position, legal_moves


class WideWordRules(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.core = available_core()
        if cls.core is None:
            raise unittest.SkipTest("Set REVERSI_EX_NATIVE_CORE to the test build")

    def assert_legal(self, rows):
        board = Position.from_rows(rows)
        for side in (Cell.BLACK, Cell.WHITE):
            reference = sum(1 << board.topology.index_at(move.coordinate) for move in legal_moves(board, side))
            self.assertEqual(self.core.legal_bits(board, side), reference)

    def test_carries_at_both_edges_and_walls(self):
        e, b, w, wall = Cell.EMPTY, Cell.BLACK, Cell.WHITE, Cell.WALL
        self.assert_legal([
            [b] + [w] * 62 + [e],
            [e] + [w] * 62 + [b],
            [b, w, e, b, w, w, wall, e] * 8,
            [e, w, b, e, wall, w, w, b] * 8,
        ])

    def test_random_width64_with_partial_word_arrays(self):
        rng = Random(2026112506)
        for height in (4, 9, 17, 31, 33, 63, 64):
            for wall_weight in (0, 5):
                rows = [rng.choices(list(Cell), weights=[12, 8, 8, wall_weight], k=64) for _ in range(height)]
                self.assert_legal(rows)

    def test_research_windows_tables_and_root_partitions(self):
        from time import monotonic

        position = Position.from_rows([
            [Cell.EMPTY, Cell.EMPTY, Cell.WHITE, Cell.EMPTY, Cell.EMPTY, Cell.EMPTY],
            [Cell.EMPTY, Cell.BLACK, Cell.BLACK, Cell.WHITE, Cell.EMPTY, Cell.EMPTY],
            [Cell.EMPTY, Cell.BLACK, Cell.WHITE, Cell.BLACK, Cell.WHITE, Cell.EMPTY],
            [Cell.EMPTY, Cell.EMPTY, Cell.WHITE, Cell.WHITE, Cell.BLACK, Cell.EMPTY],
            [Cell.EMPTY, Cell.BLACK, Cell.EMPTY, Cell.EMPTY, Cell.EMPTY, Cell.EMPTY],
            [Cell.EMPTY] * 6,
        ])
        def run(policy, all_moves):
            snaps = {}
            def record(_, result):
                snaps[result.depth] = result
            status = self.core.search_midgame(position, deadline=monotonic() + 10, depth_limit=5,
                                              all_candidates=all_moves, policy=policy, on_snapshot=record)
            self.assertEqual(status, "complete")
            self.assertEqual(set(snaps), set(range(1, 6)))
            return snaps

        reference = run(0, True)
        for policy in (16, 32, 36, 128, 130, 640):
            for all_moves in (False, True):
                for depth, snapshot in run(policy, all_moves).items():
                    exact = {line.move: line.utility for line in reference[depth].candidates}
                    self.assertEqual(snapshot.utility, max(exact.values()))
                    self.assertEqual(snapshot.selective, False)
                    self.assertEqual(len(snapshot.candidates), len(exact) if all_moves else 1)
                    for line in snapshot.candidates:
                        self.assertEqual(line.utility, exact[line.move])
