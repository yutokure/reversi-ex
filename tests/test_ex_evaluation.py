from dataclasses import replace
from random import Random
from unittest import TestCase

from reversi_ex.ai.bitboard import BitBoard, bit_indices
from reversi_ex.ai.evaluation import Evaluation, _min_flips, stable_stones
from reversi_ex.ai.result import EX_POINT_LIMIT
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
