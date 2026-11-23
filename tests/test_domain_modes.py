import unittest

from reversi_ex.domain import (
    MODE_DEFINITIONS,
    Cell,
    DiscCounts,
    Mode,
    Victory,
    assemble_dungeon_position,
    count_discs,
    initial_position,
    legal_moves,
)


class ModesTest(unittest.TestCase):
    def test_size_and_victory_constraints_apply_to_each_side(self):
        both = (Victory.MOST, Victory.LEAST)
        expected = {
            Mode.NORMAL: ((4, 4), (32, 32), (8, 8), both),
            Mode.CORNER_WALLS: ((6, 6), (32, 32), (8, 8), both),
            Mode.LEAST: ((6, 6), (32, 32), (8, 8), (Victory.LEAST,)),
            Mode.RIVER64: ((64, 32), (64, 32), (64, 32), (Victory.MOST,)),
            Mode.SANDBOX: ((4, 4), (64, 64), (8, 8), both),
            Mode.DUNGEON: ((8, 8), (40, 40), (16, 16), both),
        }
        self.assertEqual(set(MODE_DEFINITIONS), set(expected))
        for mode, (minimum, maximum, default, victories) in expected.items():
            with self.subTest(mode=mode):
                definition = MODE_DEFINITIONS[mode]
                self.assertEqual(definition.default_size, default)
                self.assertEqual(definition.victory_conditions, victories)
                self.assertEqual(definition.select_victory(None), victories[0])
                for width, height in (minimum, maximum, default, (minimum[0], maximum[1])):
                    definition.validate_dimensions(width, height)
                for width, height in (
                    (minimum[0] - 1, default[1]),
                    (default[0], minimum[1] - 1),
                    (maximum[0] + 1, default[1]),
                    (default[0], maximum[1] + 1),
                ):
                    with self.assertRaises(ValueError):
                        definition.validate_dimensions(width, height)
        with self.assertRaises(ValueError):
            initial_position(Mode.LEAST, victory=Victory.MOST)
        with self.assertRaises(ValueError):
            initial_position(Mode.RIVER64, victory=Victory.LEAST)
        with self.assertRaises(ValueError):
            initial_position(Mode.DUNGEON)

    def test_odd_rectangle_opening_and_fixed_corners(self):
        start = initial_position(Mode.NORMAL, 5, 7, victory=Victory.LEAST)
        self.assertIs(start.side_to_move, Cell.BLACK)
        self.assertIs(start.victory, Victory.LEAST)
        self.assertEqual(
            [start.cell_at(square) for square in ((1, 2), (2, 2), (1, 3), (2, 3))],
            [Cell.WHITE, Cell.BLACK, Cell.BLACK, Cell.WHITE],
        )
        self.assertEqual(
            [move.coordinate for move in legal_moves(start)], [(1, 1), (0, 2), (3, 3), (2, 4)]
        )
        corners = initial_position(Mode.CORNER_WALLS, 6, 9)
        self.assertEqual([i for i, wall in enumerate(corners.topology.wall_mask) if wall], [0, 5, 48, 53])
        self.assertEqual(count_discs(corners), DiscCounts(2, 2))
        self.assertEqual(count_discs(initial_position(Mode.LEAST)), DiscCounts(2, 2))

    def test_river_and_sandbox_presets(self):
        river = initial_position(Mode.RIVER64)
        topology = river.topology
        self.assertEqual((topology.width, topology.height), (64, 32))
        self.assertEqual(topology.wall_mask.count(0), 512)
        self.assertEqual(
            [topology.wall_mask[y * 64 : (y + 1) * 64].count(0) for y in range(32)],
            [0] * 12 + [64] * 8 + [0] * 12,
        )
        self.assertEqual(count_discs(river), DiscCounts(2, 2))
        self.assertEqual(len(legal_moves(river)), 4)
        sandbox = initial_position(Mode.SANDBOX, 4, 64)
        self.assertEqual(count_discs(sandbox), DiscCounts(0, 0))
        self.assertEqual(sandbox.topology.wall_mask.count(0), 256)

    def test_dungeon_uses_worker_opening_and_only_declared_wall_overrides(self):
        rows = [[False] * 9 for _ in range(8)]
        for x, y in ((1, 1), (2, 1), (1, 2), (2, 2), (8, 7)):
            rows[y][x] = True
        dungeon = assemble_dungeon_position(9, 8, rows, (1, 1), victory=Victory.LEAST)
        self.assertIs(dungeon.victory, Victory.LEAST)
        self.assertIs(dungeon.cell_at((1, 1)), Cell.WHITE)
        self.assertIs(dungeon.cell_at((2, 1)), Cell.BLACK)
        self.assertIs(dungeon.cell_at((8, 7)), Cell.EMPTY)
        self.assertIs(dungeon.cell_at((3, 3)), Cell.WALL)

        sparse = [[False] * 9 for _ in range(8)]
        sparse[3][3] = True
        overrides = ((4, 3), (3, 4), (4, 4))
        repaired = assemble_dungeon_position(9, 8, sparse, (3, 3), wall_overrides=overrides)
        self.assertEqual(repaired.topology.wall_mask.count(0), 4)
        self.assertIs(repaired.cell_at((4, 4)), Cell.WHITE)
        self.assertFalse(sparse[4][4])
        with self.assertRaises(ValueError):
            assemble_dungeon_position(9, 8, sparse, (3, 3))
        with self.assertRaises(ValueError):
            assemble_dungeon_position(9, 8, sparse, (3, 3), wall_overrides=(*overrides, (0, 0)))
        with self.assertRaises(ValueError):
            assemble_dungeon_position(9, 8, rows, (8, 7))
        with self.assertRaises(ValueError):
            assemble_dungeon_position(9, 8, rows[:-1], (1, 1))
