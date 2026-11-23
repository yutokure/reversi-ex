import unittest

from reversi_ex.domain import Cell, Victory
from reversi_ex.storage.legacy_board import parse_legacy_board, serialize_legacy_board


class LegacyBoardTest(unittest.TestCase):
    def test_aliases_whitespace_and_canonical_round_trip(self):
        raw = "\ufeff\r\n . 0 - _ e E \r\n\tB b W w # X\r\n\r\n 1 s S x . b\r\n W W .\t# 0 B \r\n"
        canonical = "......\nBBWW##\n####.B\nWW.#.B"
        board = parse_legacy_board(raw, side_to_move=Cell.WHITE, victory=Victory.LEAST)
        self.assertEqual((board.topology.width, board.topology.height), (6, 4))
        self.assertIs(board.side_to_move, Cell.WHITE)
        self.assertIs(board.victory, Victory.LEAST)
        self.assertEqual(serialize_legacy_board(board), canonical)
        self.assertEqual(
            parse_legacy_board(canonical, side_to_move=Cell.WHITE, victory=Victory.LEAST), board
        )
        self.assertIs(parse_legacy_board(canonical).side_to_move, Cell.BLACK)

    def test_rejects_invalid_cells_shape_and_each_dimension_outside_range(self):
        inputs = ("", " \r\n\t", "...?\n....\n....\n....", "....\n...\n....\n....")
        for text in inputs:
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_legacy_board(text)
        for width, height in ((3, 4), (4, 3), (65, 4), (4, 65)):
            with self.subTest(width=width, height=height), self.assertRaises(ValueError):
                parse_legacy_board("\n".join(["." * width] * height))
        for width, height in ((64, 4), (4, 64), (64, 64)):
            with self.subTest(width=width, height=height):
                text = "\n".join(["." * width] * height)
                self.assertEqual(serialize_legacy_board(parse_legacy_board(text)), text)
