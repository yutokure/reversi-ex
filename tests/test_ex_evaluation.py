from dataclasses import replace
from random import Random
from unittest import TestCase
from unittest.mock import patch

from reversi_ex.ai import _learned_v4
from reversi_ex.ai.bitboard import BitBoard, bit_indices
from reversi_ex.ai.evaluation import Evaluation, V4_FEATURE_NAMES, V4_WEIGHTS_ID, _learned_v4 as load_weights
from reversi_ex.ai.evaluation import _min_flips, stable_stones
from reversi_ex.ai.profiles import resolve_profile
from reversi_ex.ai.result import EX_POINT_LIMIT
from reversi_ex.ai.search import search_ex
from reversi_ex.domain import Cell, Victory, apply_move, initial_position, legal_moves, resolve_turn
from reversi_ex.domain.board import opponent
from reversi_ex.storage.legacy_board import parse_legacy_board


def _features(position, side):
    other = opponent(side)
    anchors = exposure = potential = risk = frontier = 0
    axes = ((0, 1), (2, 3), (4, 7), (5, 6))
    for index, neighbors in enumerate(position.topology.neighbors):
        if position.topology.wall_mask[index]:
            continue
        anchor = all(neighbors[first] == -1 or neighbors[second] == -1 for first, second in axes)
        state = position.stones[index]
        if anchor:
            anchors += (state == side) - (state == other)
        if state == Cell.EMPTY:
            adjacent = [position.stones[neighbor] for neighbor in neighbors if neighbor != -1]
            own, theirs = adjacent.count(side), adjacent.count(other)
            frontier += bool(own + theirs)
            exposure += own - theirs
            potential += bool(theirs) - bool(own)
            if anchor:
                risk += own - theirs
    return anchors, exposure, potential, risk, frontier


def _old_value(position, side, version):
    other = opponent(side)
    own, theirs = position.stones.count(side), position.stones.count(other)
    discs = own - theirs
    mobility = len(legal_moves(position, side)) - len(legal_moves(position, other))
    if version == 1:
        width, height = position.topology.width, position.topology.height
        corners = [position.cell_at(square) for square in ((0, 0), (width - 1, 0), (0, height - 1), (width - 1, height - 1))]
        margin = corners.count(side) - corners.count(other)
        if position.victory is Victory.LEAST:
            return -2 * discs - 18 * margin + 3 * mobility
        return discs + 24 * margin + 8 * mobility
    anchors, exposure, potential, risk, frontier = _features(position, side)
    occupied = own + theirs
    phase = 3 * occupied // (occupied + 2 * frontier)
    if position.victory is Victory.LEAST:
        return -(4 + phase) * discs - 50 * anchors + exposure + 8 * mobility
    return (1 + phase) * discs + 24 * anchors - exposure + potential + 8 * mobility - 2 * risk


def _evaluation(position, version):
    board = BitBoard(position)
    black, white = board.legal(Cell.BLACK), board.legal(Cell.WHITE)
    return Evaluation(board, position.victory, version, black, white), black, white


class ExEvaluationTest(TestCase):
    def test_compatible_scales_match_reference_domain_features(self):
        starts = (
            initial_position(),
            parse_legacy_board("##.#.\n#..B.\n.WBB.\n..WB#\n..#..\n.....\n...##"),
        )
        for start in starts:
            position = start
            random = Random(2026112311)
            for _ in range(16):
                for victory in Victory:
                    case = replace(position, victory=victory)
                    for version in (1, 2):
                        evaluation, black, white = _evaluation(case, version)
                        with self.subTest(victory=victory, version=version, position=case.position_hash):
                            self.assertEqual(evaluation.score(Cell.BLACK, black, white), _old_value(case, Cell.BLACK, version))
                            self.assertEqual(evaluation.score(Cell.WHITE, white, black), _old_value(case, Cell.WHITE, version))
                resolution = resolve_turn(position)
                if resolution.result is not None:
                    break
                position = resolution.position
                position, _ = apply_move(position, random.choice(legal_moves(position)).coordinate)

    def test_stability_proof_survives_every_continuation(self):
        starts = (
            parse_legacy_board("BBB.\nWWB.\nBWW.\n.BW."),
            parse_legacy_board("#.B#.\nBWWBB\nB.BW.\n#.BB#"),
            parse_legacy_board("WBB.#\nWWWB#\nBWW.#\nBB..#"),
        )
        count_non_anchor = count_children = 0
        for start in starts:
            initial = BitBoard(start)
            proven = {
                index: color
                for color in (Cell.BLACK, Cell.WHITE)
                for index in bit_indices(stable_stones(initial.geometry, initial.discs(color)[0]))
            }
            count_non_anchor += sum(not initial.geometry.anchors & (1 << index) for index in proven)
            pending = [start]
            visited = set()
            while pending:
                position = pending.pop()
                key = position.stones, position.side_to_move
                if key in visited:
                    continue
                visited.add(key)
                self.assertTrue(all(position.stones[index] == color for index, color in proven.items()))
                resolution = resolve_turn(position)
                if resolution.result is not None:
                    continue
                current = resolution.position
                for move in legal_moves(current):
                    self.assertTrue(proven.keys().isdisjoint(move.flipped_indices))
                    child, _ = apply_move(current, move.coordinate)
                    pending.append(child)
                    count_children += 1
        self.assertGreater(count_non_anchor, 0)
        self.assertGreater(count_children, 20)

    def test_active_area_is_recomputed_and_keeps_diagonal_connections_and_fixed_discs(self):
        position = parse_legacy_board(
            ".WB.##B...\nBWW.##B...\n#######...\n.#####....",
        )
        evaluation, black, white = _evaluation(position, 3)
        self.assertTrue(black and white)
        self.assertEqual(evaluation.capacity, 8)
        self.assertEqual(evaluation.disc_capacity, 10)
        self.assertGreater(evaluation.frozen_margin_black, 0)
        self.assertFalse(evaluation.active & (1 << position.topology.index_at((0, 3))))
        pending = [position]
        inactive = list(bit_indices(evaluation.board.geometry.playable & ~evaluation.active))
        while pending:
            child = pending.pop()
            self.assertEqual(
                [child.stones[index] for index in inactive],
                [position.stones[index] for index in inactive],
            )
            resolution = resolve_turn(child)
            if resolution.result is None:
                for move in legal_moves(resolution.position):
                    pending.append(apply_move(resolution.position, move.coordinate)[0])

        edited_stones = bytearray(position.stones)
        edited_stones[position.topology.index_at((7, 0))] = Cell.WHITE
        edited = replace(position, stones=bytes(edited_stones))
        edited_evaluation, _, _ = _evaluation(edited, 3)
        self.assertIs(evaluation.board.geometry, edited_evaluation.board.geometry)
        self.assertGreater(edited_evaluation.capacity, evaluation.capacity)
        self.assertEqual(edited_evaluation.frozen_margin_black, 0)

        diagonal = parse_legacy_board(
            ".WB.####\n####.###\n#####.##\n######.#",
        )
        diagonal_evaluation, _, _ = _evaluation(diagonal, 3)
        self.assertEqual(diagonal_evaluation.capacity, 7)
        self.assertTrue(diagonal_evaluation.active & (1 << diagonal.topology.index_at((6, 3))))

    def test_least_forced_capture_uses_the_minimum_legal_take(self):
        position = parse_legacy_board(
            "WWW.\nBBBB\n.BBW\n..B.", side_to_move=Cell.WHITE, victory=Victory.LEAST,
        )
        evaluation, black, white = _evaluation(position, 3)
        choices = [len(move.flipped_indices) for move in legal_moves(position, Cell.WHITE)]
        self.assertEqual((min(choices), max(choices)), (1, 4))
        self.assertEqual(_min_flips(evaluation.board, Cell.WHITE, white, None), 1)
        self.assertEqual(_min_flips(evaluation.board, Cell.WHITE, 0, None), 0)
        for victory in Victory:
            case = replace(position, victory=victory)
            scored, black, white = _evaluation(case, 3)
            result = scored.score(Cell.BLACK, black, white)
            self.assertEqual(result, -scored.score(Cell.WHITE, white, black))
            self.assertLess(abs(result), EX_POINT_LIMIT)
        most, _, _ = _evaluation(replace(position, victory=Victory.MOST), 3)
        self.assertNotEqual(
            evaluation.score(Cell.WHITE, white, black), -most.score(Cell.WHITE, white, black),
        )

    def test_v4_preserves_color_mirror_and_rotation_symmetry_on_rectangular_terrain(self):
        rows = (".WB.##B...", "BWW.##B...", "#######...", ".#####....")
        transpose = tuple("".join(column) for column in zip(*rows))
        for victory in Victory:
            vectors = []
            for grid in (rows, transpose):
                for orient in (grid, grid[::-1]):
                    for mirror in (False, True):
                        transformed = tuple(row[::-1] if mirror else row for row in orient)
                        case = parse_legacy_board("\n".join(transformed), victory=victory)
                        eval_v4, black, white = _evaluation(case, 4)
                        vector = eval_v4.feature_vector(Cell.BLACK, black, white)
                        vectors.append(vector)
                        self.assertEqual(len(vector), len(V4_FEATURE_NAMES[victory]))
                        self.assertEqual(vector, tuple(-v for v in eval_v4.feature_vector(Cell.WHITE, white, black)))
                        self.assertEqual(eval_v4.asset_id, V4_WEIGHTS_ID)
                        self.assertEqual(eval_v4.scoring_id, f"ex_pt_v4_{victory.value}")
                        self.assertLess(abs(eval_v4.score(Cell.BLACK, black, white)), EX_POINT_LIMIT)
                        swapped = tuple(row.translate(str.maketrans("BW", "WB")) for row in transformed)
                        colors, sw_black, sw_white = _evaluation(
                            parse_legacy_board("\n".join(swapped), victory=victory), 4,
                        )
                        self.assertEqual(vector, colors.feature_vector(Cell.WHITE, sw_white, sw_black))
            self.assertTrue(all(vector == vectors[0] for vector in vectors))

    def test_v4_material_keeps_closed_regions_out_of_positional_features(self):
        open_rows = (".WB.##....", "BWW.##....", "#######...", ".#####....")
        closed_rows = (".WB.##B...", "BWW.##B...", "#######...", ".#####....")
        for victory in Victory:
            closed, closed_black, closed_white = _evaluation(
                parse_legacy_board("\n".join(closed_rows), victory=victory), 4,
            )
            open_board, open_black, open_white = _evaluation(
                parse_legacy_board("\n".join(open_rows), victory=victory), 4,
            )
            closed_vector = closed.feature_vector(Cell.BLACK, closed_black, closed_white)
            open_vector = open_board.feature_vector(Cell.BLACK, open_black, open_white)
            self.assertEqual(closed_vector[2:], open_vector[2:])
            self.assertGreater(closed_vector[1], 0)
            self.assertEqual(open_vector[1], 0)

    def test_learned_v4_reports_verified_asset_and_a_distinct_scale(self):
        profile = resolve_profile("ex", "very_hard")
        self.assertNotEqual(search_ex(initial_position(), profile, fixed_depth=2).asset_id,
                            f"sha256:{_learned_v4.SHA256}")
        for victory in Victory:
            position = initial_position(victory=victory)
            learned, black, white = _evaluation(position, 5)
            self.assertEqual(learned.score(Cell.BLACK, black, white), -learned.score(Cell.WHITE, white, black))
            result = search_ex(position, profile, fixed_depth=2, evaluation_version=5)
            self.assertEqual(result.asset_id, f"sha256:{_learned_v4.SHA256}")
            self.assertEqual(result.scoring_id, f"ex_pt_v5_{victory.value}")

    def test_corrupt_learned_asset_is_reported_instead_of_silently_replaced(self):
        load_weights.cache_clear()
        self.addCleanup(load_weights.cache_clear)
        with patch.object(_learned_v4, "PAYLOAD", _learned_v4.PAYLOAD + b" "):
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                _evaluation(initial_position(), 5)
