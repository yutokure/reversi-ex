from dataclasses import FrozenInstanceError
import unittest

from reversi_ex.domain import (
    BoardTopology,
    Cell,
    DiscCounts,
    IllegalMove,
    Position,
    Victory,
    apply_move,
    count_discs,
    initial_position,
    iter_legal_moves,
    legal_moves,
    move_at,
    resolve_turn,
)
from reversi_ex.storage.legacy_board import parse_legacy_board


class BoardRulesTest(unittest.TestCase):
    def test_all_eight_captures_use_the_same_scan_for_play_and_search(self):
        board = parse_legacy_board("B.B.B\n.WWW.\nBW.WB\n.WWW.\nB.B.B")
        updated, move = apply_move(board, (2, 2))
        captures = {
            capture.direction: tuple(board.topology.coordinates(i) for i in capture.indices)
            for capture in move.captures
        }
        self.assertEqual(captures, {
            (-1, -1): ((1, 1),), (0, -1): ((2, 1),), (1, -1): ((3, 1),),
            (-1, 0): ((1, 2),),                         (1, 0): ((3, 2),),
            (-1, 1): ((1, 3),),   (0, 1): ((2, 3),),   (1, 1): ((3, 3),),
        })
        buffer = bytearray(board.stones)
        self.assertIn(move, tuple(iter_legal_moves(board.topology, buffer, Cell.BLACK)))
        self.assertEqual(move_at(board.topology, buffer, (2, 2), Cell.BLACK), move)
        self.assertEqual(bytes(buffer), board.stones)
        self.assertEqual(count_discs(board), DiscCounts(8, 8))
        self.assertEqual(count_discs(updated), DiscCounts(17, 0))
        self.assertIs(updated.topology, board.topology)
        self.assertIs(updated.side_to_move, Cell.WHITE)

    def test_wall_empty_edge_and_occupied_origin_stop_capture(self):
        for row in (".W#B", ".W.B", ".WWW"):
            with self.subTest(row=row):
                board = parse_legacy_board(row + "\n....\n....\n....")
                self.assertIsNone(move_at(board.topology, board.stones, (0, 0), Cell.BLACK))
        board = parse_legacy_board(".W#B\n....\n....\n.WWB")
        move = move_at(board.topology, board.stones, (0, 3), Cell.BLACK)
        self.assertEqual(move.flipped_indices, (13, 14))
        for square in ((-1, 0), (4, 0), (0, 4), (1, 0), (2, 0), (True, 3)):
            with self.subTest(square=square), self.assertRaises(IllegalMove):
                apply_move(board, square)
        edge = parse_legacy_board("....\nWB..\n....\n....")
        self.assertIsNone(move_at(edge.topology, edge.stones, (3, 0), Cell.BLACK))

    def test_position_and_topology_are_immutable_and_validate_canonical_buffers(self):
        rows = [[Cell.EMPTY] * 4 for _ in range(4)]
        rows[0][0] = Cell.WALL
        position = Position.from_rows(rows)
        rows[0][0] = Cell.BLACK
        self.assertIs(position.cell_at((0, 0)), Cell.WALL)
        self.assertEqual(position.topology.neighbors[0], (-1,) * 8)
        self.assertEqual(position.topology.neighbors[1][1], -1)
        with self.assertRaises(FrozenInstanceError):
            position.side_to_move = Cell.WHITE
        with self.assertRaises(FrozenInstanceError):
            position.topology.width = 5
        with self.assertRaises(ValueError):
            BoardTopology(4, 4, bytes([2]) + bytes(15))
        with self.assertRaises(ValueError):
            Position(position.topology, bytes([Cell.BLACK]) + bytes(15))
        with self.assertRaises(ValueError):
            Position(position.topology, bytes(16), Cell.EMPTY)
        with self.assertRaises(ValueError):
            Position(position.topology, bytearray(16))

    def test_position_hash_identifies_rule_turn_geometry_and_contents(self):
        start = initial_position(width=4, height=5)
        self.assertEqual(start.position_hash, initial_position(width=4, height=5).position_hash)
        moved, _ = apply_move(start, (1, 0))
        walled = BoardTopology(4, 5, bytes([1]) + bytes(19))
        alternatives = (
            moved.with_turn(Cell.BLACK),
            start.with_turn(Cell.WHITE),
            Position(start.topology, start.stones, victory=Victory.LEAST),
            Position(walled, start.stones),
            Position(BoardTopology(5, 4, bytes(20)), start.stones),
        )
        self.assertEqual(len({p.position_hash for p in (start, *alternatives)}), 6)

    def test_pass_terminal_actual_counts_zero_and_draw(self):
        board = parse_legacy_board(".WB#\n####\n####\n####", side_to_move=Cell.WHITE)
        turn = resolve_turn(board)
        self.assertIs(turn.passed, Cell.WHITE)
        self.assertIsNone(turn.result)
        self.assertEqual(legal_moves(board), ())
        self.assertEqual([move.coordinate for move in legal_moves(turn.position)], [(0, 0)])
        self.assertIsNone(resolve_turn(turn.position).passed)

        for victory, winner in ((Victory.MOST, Cell.BLACK), (Victory.LEAST, Cell.WHITE)):
            with self.subTest(victory=victory):
                terminal = parse_legacy_board("B...\n.#..\n....\n....", victory=victory)
                turn = resolve_turn(terminal)
                self.assertIsNone(turn.passed)
                self.assertIs(turn.result.winner, winner)
                self.assertEqual(turn.result.counts, DiscCounts(1, 0))
                draw = parse_legacy_board("B##W\n####\n....\n....", victory=victory)
                self.assertIsNone(resolve_turn(draw).result.winner)
