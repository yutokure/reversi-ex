"""Cross-check every reachable standard 4×4 state against a coordinate oracle."""

from dataclasses import replace
import unittest

from reversi_ex.domain import Cell, DiscCounts, Victory, apply_move, initial_position, legal_moves, resolve_turn

_BLACK, _WHITE, _EMPTY = map(ord, "BW.")
_CELLS = bytes.maketrans(bytes((0, 1, 2)), b".BW")


def _reference_moves(board, color, other):
    moves = {}
    for target, cell in enumerate(board):
        if cell != _EMPTY:
            continue
        x, y = target % 4, target // 4
        captures = {}
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                if (dx, dy) == (0, 0):
                    continue
                column, row = x + dx, y + dy
                line = []
                while 0 <= column < 4 and 0 <= row < 4:
                    index = row * 4 + column
                    if board[index] != other:
                        if line and board[index] == color:
                            captures[(dx, dy)] = tuple(line)
                        break
                    line.append(index)
                    column += dx
                    row += dy
        if captures:
            moves[(x, y)] = captures
    return moves


class ReachableFourByFourTest(unittest.TestCase):
    def test_legal_move_sequences_and_terminal_outcomes(self):
        pending = [(initial_position(width=4, height=4), b".....WB..BW.....", _BLACK)]
        seen = set()
        passed_count = 0
        terminal_count = 0
        while pending:
            position, board, color = pending.pop()
            key = board, color
            if key in seen:
                continue
            seen.add(key)
            self.assertEqual(position.stones.translate(_CELLS), board)
            self.assertIs(position.side_to_move, Cell.BLACK if color == _BLACK else Cell.WHITE)
            other = _WHITE if color == _BLACK else _BLACK
            expected = _reference_moves(board, color, other)
            actual = legal_moves(position)
            self.assertEqual(tuple(move.coordinate for move in actual), tuple(expected))
            resolution = resolve_turn(position)
            if expected:
                self.assertIsNone(resolution.passed)
                self.assertIsNone(resolution.result)
                self.assertIs(resolution.position, position)
                for move in actual:
                    captures = expected[move.coordinate]
                    self.assertEqual({line.direction: line.indices for line in move.captures}, captures)
                    updated, applied = apply_move(position, move.coordinate)
                    self.assertEqual(applied, move)
                    x, y = move.coordinate
                    next_board = bytearray(board)
                    next_board[y * 4 + x] = color
                    for indices in captures.values():
                        for index in indices:
                            next_board[index] = color
                    next_board = bytes(next_board)
                    self.assertEqual(updated.stones.translate(_CELLS), next_board)
                    pending.append((updated, next_board, other))
            elif _reference_moves(board, other, color):
                self.assertIs(resolution.passed, position.side_to_move)
                self.assertIsNone(resolution.result)
                self.assertEqual(resolution.position.stones, position.stones)
                pending.append((resolution.position, board, other))
                passed_count += 1
            else:
                black, white = board.count(_BLACK), board.count(_WHITE)
                self.assertIsNone(resolution.passed)
                self.assertEqual(resolution.result.counts, DiscCounts(black, white))
                minority = resolve_turn(replace(position, victory=Victory.LEAST)).result
                self.assertEqual(minority.counts, resolution.result.counts)
                if black == white:
                    self.assertIsNone(resolution.result.winner)
                    self.assertIsNone(minority.winner)
                else:
                    self.assertIs(resolution.result.winner, Cell.BLACK if black > white else Cell.WHITE)
                    self.assertIs(minority.winner, Cell.BLACK if black < white else Cell.WHITE)
                terminal_count += 1
        self.assertEqual((len(seen), passed_count, terminal_count), (62_789, 8_988, 6_168))
