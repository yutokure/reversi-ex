"""EX bitsets checked against the shared domain rules."""

from dataclasses import replace
from random import Random
import unittest

from reversi_ex.ai.bitboard import BitBoard, bit_indices
from reversi_ex.domain import (
    MODE_DEFINITIONS, Cell, Mode, Position, Victory, apply_move, count_discs,
    initial_position, legal_moves, resolve_turn,
)
from reversi_ex.domain.board import DIRECTIONS
from reversi_ex.domain.modes import assemble_dungeon_position


def _position(rows, *, side_to_move=Cell.BLACK, victory=Victory.MOST):
    cells = dict(zip(".BW#", Cell))
    return Position.from_rows(
        ([cells[char] for char in row] for row in rows), side_to_move=side_to_move, victory=victory,
    )


def _mask(indices):
    return sum(1 << index for index in indices)


class BitBoardTest(unittest.TestCase):
    def assert_board(self, board, position):
        counts = count_discs(position)
        self.assertEqual((board.black_count, board.white_count), (counts.black, counts.white))
        for color, discs in ((Cell.BLACK, board.black), (Cell.WHITE, board.white)):
            self.assertEqual(tuple(bit_indices(discs)), tuple(
                index for index, stone in enumerate(position.stones) if stone == color
            ))
        empty = tuple(index for index, (stone, wall) in enumerate(
            zip(position.stones, position.topology.wall_mask)
        ) if not stone and not wall)
        self.assertEqual(tuple(bit_indices(board.empty)), empty)
        self.assertEqual(tuple(bit_indices(board.frontier)), tuple(
            index for index in empty if any(
                neighbor != -1 and position.stones[neighbor]
                for neighbor in position.topology.neighbors[index]
            )
        ))

    def assert_legal_moves(self, board, position):
        topology = position.topology
        for side in (Cell.BLACK, Cell.WHITE):
            expected = legal_moves(position, side)
            expected_indices = tuple(topology.index_at(move.coordinate) for move in expected)
            self.assertEqual(tuple(bit_indices(board.legal(side))), expected_indices)
            for index, move in zip(expected_indices, expected):
                self.assertEqual(board.flips(side, 1 << index), _mask(move.flipped_indices))

    def test_make_and_unmake_for_all_mode_victory_combinations(self):
        for mode, definition in MODE_DEFINITIONS.items():
            for victory in definition.victory_conditions:
                with self.subTest(mode=mode, victory=victory):
                    if mode is Mode.DUNGEON:
                        floors = tuple(tuple(
                            1 < x < 15 and 1 < y < 6 or 5 < x < 10 and 5 <= y < 11
                            for x in range(17)
                        ) for y in range(13))
                        position = assemble_dungeon_position(17, 13, floors, (7, 4), victory=victory)
                    elif mode is Mode.SANDBOX:
                        position = _position(
                            (".#..B....", ".#...W...", "....WB...", "...#W...#", ".#..W....", "##......."),
                            victory=victory,
                        )
                    elif mode is Mode.RIVER64:
                        position = initial_position(mode, victory=victory)
                    else:
                        position = initial_position(mode, 7, 9, victory=victory)
                    board = BitBoard(position)
                    root_key = board.key(position.side_to_move)
                    states = []
                    rng = Random(18)
                    for _ in range(16):
                        self.assert_board(board, position)
                        self.assert_legal_moves(board, position)
                        resolution = resolve_turn(position)
                        if resolution.result is not None:
                            break
                        turn = resolution.position.side_to_move
                        move = rng.choice(legal_moves(resolution.position))
                        destination = 1 << position.topology.index_at(move.coordinate)
                        undo = board.make(turn, destination, board.flips(turn, destination))
                        states.append((undo, position))
                        position, _ = apply_move(resolution.position, move.coordinate)
                    for undo, position in reversed(states):
                        board.unmake(undo)
                        self.assert_board(board, position)
                    self.assertEqual(board.key(position.side_to_move), root_key)

    def test_dense_edited_positions_and_row_boundaries(self):
        rng = Random(223)
        for width, height in ((4, 9), (7, 9), (33, 11), (63, 23), (64, 64)):
            for _ in range(5):
                with self.subTest(width=width, height=height):
                    position = _position(tuple(
                        "".join(rng.choices(".BW#", weights=(2, 5, 5, 1), k=width))
                        for _ in range(height)
                    ))
                    board = BitBoard(position)
                    self.assert_board(board, position)
                    self.assert_legal_moves(board, position)
        position = _position(("......W", "B......", ".......", "......."))
        self.assert_legal_moves(BitBoard(position), position)
        self.assertFalse(BitBoard(position).legal(Cell.BLACK))

    def test_a_62_stone_ray_in_river64(self):
        river = initial_position(Mode.RIVER64)
        stones = bytearray(len(river.stones))
        start = 12 * 64
        stones[start + 1 : start + 63] = bytes([Cell.WHITE]) * 62
        stones[start + 63] = Cell.BLACK
        position = replace(river, stones=bytes(stones))
        board = BitBoard(position)
        self.assert_legal_moves(board, position)
        self.assertEqual(board.legal(Cell.BLACK), 1 << start)
        self.assertEqual(board.flips(Cell.BLACK, 1 << start).bit_count(), 62)

        # A wall inside the same line stops capture.
        walls = bytearray(river.topology.wall_mask)
        walls[start + 32] = 1
        stones[start + 32] = Cell.EMPTY
        position = replace(position, topology=replace(river.topology, wall_mask=bytes(walls)), stones=bytes(stones))
        board = BitBoard(position)
        self.assert_legal_moves(board, position)
        self.assertFalse(board.legal(Cell.BLACK))

    def test_one_placement_flips_more_than_64_discs(self):
        width = 64
        rows = [["."] * width for _ in range(64)]
        x, y = 31, 31
        for dx, dy in DIRECTIONS:
            for distance in range(1, 26):
                rows[y + distance * dy][x + distance * dx] = "W"
            rows[y + 26 * dy][x + 26 * dx] = "B"
        position = _position(rows, victory=Victory.LEAST)
        board = BitBoard(position)
        destination = 1 << (y * width + x)
        self.assertTrue(board.legal(Cell.BLACK) & destination)
        flipped = board.flips(Cell.BLACK, destination)
        self.assertEqual(flipped.bit_count(), 200)
        forward, _ = apply_move(position, (x, y))
        undo = board.make(Cell.BLACK, destination, flipped)
        self.assert_board(board, forward)
        result = resolve_turn(forward).result
        self.assertIs(result.winner, Cell.WHITE)
        self.assertFalse(board.legal(Cell.BLACK) | board.legal(Cell.WHITE))
        self.assertTrue(board.empty)
        board.unmake(undo)
        self.assert_board(board, position)

    def test_components_use_diagonals_and_recheck_activity_after_editing(self):
        rows = (".B###W.", "##W##..", "###.###", "#######")
        position = _position(rows)
        board = BitBoard(position)
        left = _mask((0, 1, 9, 17))
        right = _mask((5, 6, 12, 13))
        self.assertEqual(board.geometry.components, (left, right))
        self.assertEqual(board.active_area(board.legal(Cell.BLACK) | board.legal(Cell.WHITE)), left)
        edited = BitBoard(_position((".B###WB", "##.##..", "###.###", "#######")))
        self.assertIs(board.geometry, edited.geometry)
        self.assertEqual(edited.active_area(edited.legal(Cell.BLACK) | edited.legal(Cell.WHITE)), 0)

    def test_forced_pass_preserves_board_and_turn_key(self):
        position = _position(
            (".WB#", "####", "####", "..##"), side_to_move=Cell.WHITE, victory=Victory.LEAST,
        )
        board = BitBoard(position)
        self.assertFalse(board.legal(Cell.WHITE))
        self.assertEqual(board.legal(Cell.BLACK), 1)
        resolution = resolve_turn(position)
        self.assertIs(resolution.passed, Cell.WHITE)
        self.assert_board(board, resolution.position)
        self.assertNotEqual(board.key(Cell.WHITE), board.key(Cell.BLACK))
        undo = board.make(Cell.BLACK, 1, board.flips(Cell.BLACK, 1))
        child, _ = apply_move(resolution.position, (0, 0))
        self.assert_board(board, child)
        self.assertIs(resolve_turn(child).result.winner, Cell.WHITE)
        self.assertTrue(board.empty)
        board.unmake(undo)
        self.assert_board(board, position)

    def test_geometry_budget_and_cache_limit(self):
        class TimeExpired(Exception):
            pass

        position = initial_position(width=31, height=31)
        calls = 0

        def stop():
            nonlocal calls
            calls += 1
            if calls == 3:
                raise TimeExpired

        with self.assertRaises(TimeExpired):
            BitBoard(position, check_stop=stop)
        geometry = BitBoard(position).geometry
        for width in (24, 25, 26, 27):
            BitBoard(initial_position(width=width, height=29))
        self.assertIsNot(BitBoard(position).geometry, geometry)


if __name__ == "__main__":
    unittest.main()
