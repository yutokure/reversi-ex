"""Local motif and terminal teacher regressions."""

from hashlib import sha256
import json
from pathlib import Path
from random import Random
from runpy import run_path
from tempfile import TemporaryDirectory
from time import monotonic
import unittest

from reversi_ex.ai.pattern_v6 import ASSET_SCHEMA, TARGET, WEIGHT_SCALE, PatternModel, PatternState
from reversi_ex.domain import Cell, Mode, Position, Victory, apply_move, initial_position, legal_moves, resolve_turn
from reversi_ex.storage.legacy_board import parse_legacy_board


class ExPatternTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(__file__).resolve().parents[1]
        cls.teachers = run_path(str(root / "tools/train-ex-pattern.py"))
        cls.ranking = run_path(str(root / "tools/research-exrr-teacher.py"))

    def test_positions_preserve_pattern_geometry_and_color_symmetry(self):
        position = parse_legacy_board(
            "#.W...B\nB#W.W..\n..B.W#.\n.B.BW..\n..W..B#",
        )
        topology = position.topology
        grid = tuple(
            tuple(position.cell_at((x, y)) for x in range(topology.width)) for y in range(topology.height)
        )
        rotation = Position.from_rows(reversed(tuple(zip(*grid))))
        swapped = {Cell.BLACK: Cell.WHITE, Cell.WHITE: Cell.BLACK}
        color_inversion = Position.from_rows(
            ((swapped.get(cell, cell) for cell in row) for row in grid),
            side_to_move=Cell.WHITE,
        )
        reference = PatternState(position).features(Cell.BLACK)
        self.assertTrue(reference)
        self.assertEqual(reference, PatternState(rotation).features(Cell.BLACK))
        self.assertEqual(reference, PatternState(color_inversion).features(Cell.WHITE))
        self.assertEqual({key: -value for key, value in reference.items()},
                         PatternState(position).features(Cell.WHITE))

    def test_spatial_motifs_distinguish_equal_material(self):
        first = parse_legacy_board("BB..#\n....W\n..W..\n#....\n.....")
        second = parse_legacy_board("B...#\n.B..W\n..W..\n#....\n.....")
        self.assertEqual(first.stones.count(Cell.BLACK), second.stones.count(Cell.BLACK))
        self.assertEqual(first.stones.count(Cell.WHITE), second.stones.count(Cell.WHITE))
        self.assertNotEqual(PatternState(first).features(Cell.BLACK), PatternState(second).features(Cell.BLACK))

    def test_delta_and_unmake_match_full_reencoding(self):
        position = initial_position(Mode.CORNER_WALLS, 7, 9, victory=Victory.LEAST)
        state = PatternState(position)
        random = Random(2714)
        history = []
        for _ in range(24):
            position = resolve_turn(position).position
            moves = legal_moves(position)
            if not moves:
                break
            after, move = apply_move(position, random.choice(moves).coordinate)
            changed = (*move.flipped_indices, position.topology.index_at(move.coordinate))
            history.append((position, changed))
            state.apply({index: Cell(after.stones[index]) for index in changed})
            self.assertEqual(state.features(after.side_to_move), PatternState(after).features(after.side_to_move))
            position = after
        while history:
            before, changed = history.pop()
            state.apply({index: Cell(before.stones[index]) for index in changed})
            self.assertEqual(state.features(before.side_to_move), PatternState(before).features(before.side_to_move))

    def test_asset_checksum_and_rule_head(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        path = directory / "asset.json"
        raw = {
            "schema": ASSET_SCHEMA, "target": TARGET, "weight_scale": WEIGHT_SCALE,
            "weights": {"most": {"-1": WEIGHT_SCALE}, "least": {}},
        }
        path.write_text(json.dumps(raw), encoding="utf-8")
        digest = sha256(path.read_bytes()).hexdigest()
        model = PatternModel.load(path, expected_sha256=digest)
        self.assertEqual(model.asset_id, f"sha256:{digest}")
        self.assertEqual(model.predict(initial_position(victory=Victory.LEAST)), 0)
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            PatternModel.load(path, expected_sha256="0000")
        raw["weights"]["most"]["99999999"] = 7
        path.write_text(json.dumps(raw), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "pattern weight or key"):
            PatternModel.load(path)

    def test_exact_teacher_retains_root_perspective_on_pass_and_zero_stones(self):
        oracle = self.teachers["exact_utility"]
        forced_pass = ".BW#\n####\n####\n####"
        terminal = "B###\n####\n####\n###."
        for rule, sign in ((Victory.MOST, 1), (Victory.LEAST, -1)):
            with self.subTest(rule=rule):
                passing = parse_legacy_board(forced_pass, victory=rule)
                self.assertEqual(resolve_turn(passing).passed, Cell.BLACK)
                self.assertEqual(oracle(passing, monotonic() + 1), -3 * sign)
                self.assertEqual(oracle(passing.with_turn(Cell.WHITE), monotonic() + 1), 3 * sign)
                self.assertEqual(oracle(parse_legacy_board(terminal, victory=rule), monotonic() + 1), sign)

    def test_candidate_teacher_preserves_ties_and_physical_minority_margin(self):
        position = parse_legacy_board("W...\nBWWW\n.BBW\n..BW")
        row = self.ranking["compare"](None, position, "end", monotonic() + 3)
        values = {tuple(c["move"]): (c["teacher_score"], c["rank"]) for c in row["candidates"]}
        self.assertEqual(values, {(1, 0): (-14, 2), (2, 0): (-14, 2), (3, 0): (-11, 1)})
        minority = Position(position.topology, position.stones, position.side_to_move, Victory.LEAST)
        row = self.ranking["compare"](None, minority, "end", monotonic() + 3)
        for candidate in row["candidates"]:
            self.assertEqual(candidate["teacher_score"], -candidate["root_disc_margin"])

    def test_candidate_teacher_scores_forced_reply_from_original_mover(self):
        position = parse_legacy_board(
            "WWW#WBBBB#\nW#B#W##B.W\nWBBBBBBBBB\nWBWBWBBB##\nBBBWBWBWBW\nWBBBBWBBBB\n"
            "###.#W#WBW\n...#BWWWWW", side_to_move=Cell.WHITE,
        )
        row = self.ranking["compare"](None, position, "end", monotonic() + 3)
        best = min(row["candidates"], key=lambda c: c["rank"])
        self.assertEqual((best["move"], best["teacher_score"], best["pass"]), ((8, 1), 3, True))
        self.assertEqual(best["child_turn"], "BLACK")
        self.assertEqual(row["bound"], "exact")

    def test_dataset_resume_rejects_mislabeled_values_or_fixture_overlap(self):
        validate = self.teachers["validate_dataset"]
        plan = {7: ("train", Victory.MOST, "standard")}
        game = {"game_seed": 7, "split": "train", "rule": "most", "family": "standard",
                "status": "complete", "samples": 1}
        row = {**game, "id": "distinct", "teacher": "rollout", "active_empty": 27,
               "utility": 10, "playable": 64}
        data = {"games": [game], "rows": [row]}
        validate(data, set(), plan)
        with self.assertRaisesRegex(ValueError, "overlaps a fixture"):
            validate(data, {"distinct"}, plan)
        row["utility"] = 1000
        with self.assertRaisesRegex(ValueError, "physical terminal-margin"):
            validate(data, set(), plan)
