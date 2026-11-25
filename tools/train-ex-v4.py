"""Generate supervised EX v4 coefficients from deterministic, disjoint games."""

import argparse
from collections import Counter, defaultdict
from dataclasses import replace
from hashlib import sha256
from itertools import product
import json
from math import isqrt
from pathlib import Path
from random import Random
from runpy import run_path
from sys import stderr
from time import monotonic

from reversi_ex.ai.bitboard import BitBoard, bit_indices
from reversi_ex.ai.evaluation import Evaluation, V4_COEFFICIENTS, V4_FEATURE_NAMES, V4_FEATURE_SCALE
from reversi_ex.ai.profiles import resolve_profile
from reversi_ex.ai.result import CandidateRange
from reversi_ex.ai.search import search_ex
from reversi_ex.domain import BoardTopology, Cell, Mode, Position, Victory, initial_position, opponent
from reversi_ex.generation.dungeon import generate_dungeon
from reversi_ex.storage.json_files import read_json, write_json
from reversi_ex.storage.legacy_board import parse_legacy_board

ROOT = Path(__file__).resolve().parents[1]
FAMILIES = ("small", "standard", "odd", "corners", "sandbox", "river", "dungeon", "sparse", "dense")
SPLITS = ("train", "tune", "test")
PROFILE = replace(resolve_profile("ex", "very_hard"), budget_ms=3_000)
ORACLE = run_path(str(ROOT / "tools/benchmark-exai.py"))["reference_utilities"]
DATA_VERSION = 1


def json_bytes(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode("ascii")


def orbit(position):
    """Remove duplicates up to rotations, reflection and relabeling both colors."""
    width = position.topology.width
    cells = bytes(
        3 if wall else 0 if not stone else 1 if stone == position.side_to_move else 2
        for stone, wall in zip(position.stones, position.topology.wall_mask)
    )
    rows = tuple(cells[start:start + width] for start in range(0, len(cells), width))
    transpose = tuple(bytes(column) for column in zip(*rows))
    canonical = min(
        tuple(row[::-1] for row in order) if mirror else order
        for grid in (rows, transpose) for order in (grid, grid[::-1]) for mirror in (False, True)
    )
    return sha256(bytes((len(canonical), int(position.victory is Victory.LEAST))) + b"".join(canonical)).hexdigest()


def fixture_identities():
    identities, seeds = set(), set()
    for path in (ROOT / "tests/fixtures/exai").glob("*.json"):
        data = read_json(path)
        for row in data if isinstance(data, list) else (data,):
            victory = Victory(row["victory"])
            position = parse_legacy_board(
                "\n".join(row["rows"]), side_to_move=Cell[row["turn"].upper()], victory=victory,
            )
            identities.add(orbit(position))
            seed = row.get("generator", {}).get("seed")
            if type(seed) is int:
                seeds.add(seed)
    return identities, seeds


def start_position(family, rule, random, generation_seeds):
    if family in ("small", "standard", "odd", "corners", "river"):
        mode, size = {
            "small": (Mode.NORMAL, (4, 4)), "standard": (Mode.NORMAL, (8, 8)),
            "odd": (Mode.NORMAL, (5, 7)), "corners": (Mode.CORNER_WALLS, (8, 8)),
            "river": (Mode.RIVER64, (64, 32)),
        }[family]
        return initial_position(mode, *size, victory=rule)
    if family == "dungeon":
        seed = random.randrange(2**32)
        while seed in generation_seeds:
            seed = random.randrange(2**32)
        generation_seeds.add(seed)
        return generate_dungeon(8, 8, seed=seed, victory=rule).position

    if family == "sandbox":
        text = ".........\n..WB#....\n..BW#....\n....#....\n#########\n...#..BW.\n...#..WB."
        return parse_legacy_board(text, victory=rule)
    topology = BoardTopology(64, 64, bytes(64 * 64))
    stones = bytearray(64 * 64)
    if family == "dense":
        stones = bytearray(random.choices((1, 2), k=len(stones)))
        for hole in random.sample(range(len(stones)), 5):
            stones[hole] = 0
    else:
        for index, stone in ((2015, 2), (2016, 1), (2079, 1), (2080, 2)):
            stones[index] = stone
    return Position(topology, bytes(stones), victory=rule)


def snapshots(start, random):
    """Sample spaced positions from games played by two cheap policies."""
    board = BitBoard(start)
    side = start.side_to_move
    capacity = board.geometry.playable.bit_count()
    horizon = min(64, board.empty.bit_count())
    stages = {max(2, horizon // 6), horizon // 2, max(horizon // 2, horizon - 4)}
    policies = random.choice((False, True)), random.choice((False, True))
    for ply in range(horizon):
        other = opponent(side)
        moves = board.legal(side)
        if not moves:
            side, other = other, side
            moves = board.legal(side)
            if not moves:
                break
        if ply in stages or (ply == 0 and capacity - board.black_count - board.white_count <= 5):
            stones = bytearray(len(start.stones))
            for color in (Cell.BLACK, Cell.WHITE):
                for index in bit_indices(board.discs(color)[0]):
                    stones[index] = color
            yield Position(start.topology, bytes(stones), side, start.victory)
        options = list(bit_indices(moves))
        selected = random.choice(options)
        if ply >= 3 and policies[side - 1] and len(options) > 1:
            choices = random.sample(options, min(len(options), 8))
            if start.victory is Victory.LEAST:
                selected = min(choices, key=lambda index: board.flips(side, 1 << index).bit_count())
            else:
                selected = max(choices, key=lambda index: bool((1 << index) & board.geometry.anchors) * 20
                               - board.flips(side, 1 << index).bit_count())
        move = 1 << selected
        board.make(side, move, board.flips(side, move))
        side = other


def training_row(position, family, split, identity, deadline):
    side = position.side_to_move
    board = BitBoard(position)
    legal, opposing = board.legal(side), board.legal(opponent(side))
    evaluator = Evaluation(board, position.victory, 4, legal, opposing)
    empties = (board.empty & evaluator.active).bit_count()
    kind = "exact" if empties <= 5 else "depth"
    if kind == "exact":
        values = ORACLE(position)
        value = max(values.values())
        target = int(value * 1024 / (8 * isqrt(evaluator.disc_capacity) + abs(value)))
    else:
        depth = 2 if evaluator.capacity <= 160 else 1
        result = search_ex(
            position, PROFILE, fixed_depth=depth, evaluation_version=3,
            candidate_range=CandidateRange.BEST_MOVE, deadline=deadline,
        )
        if result.status == "timeout" or result.score is None:
            raise TimeoutError("Teacher search did not finish")
        target = result.score
        if result.value_kind != "ex_points":
            value = -target if position.victory is Victory.LEAST else target
            target = int(value * 1024 / (8 * isqrt(evaluator.disc_capacity) + abs(value)))
    return {
        "id": identity, "group": family, "split": split, "rule": position.victory.value,
        "terrain": "open" if board.geometry.playable.bit_count() == len(position.stones) else "walls",
        "phase": min(2, 3 * (evaluator.capacity - empties) // max(1, evaluator.capacity)),
        "features": evaluator.feature_vector(side, legal, opposing), "target": target, "teacher": kind,
    }


def collect(args):
    config = {"seed": args.seed, "games_per_group": args.games, "recipe": DATA_VERSION}
    identities, generation_seeds = fixture_identities()
    state = {
        "config": config, "next_game": 0, "rows": [], "seed_list": sorted(generation_seeds),
    }
    if args.checkpoint.exists():
        state = read_json(args.checkpoint)
        if state["config"] != config:
            raise ValueError("Checkpoint has different training parameters.")
        generation_seeds = set(state["seed_list"])
    identities.update(row["id"] for row in state["rows"])
    games = [
        (split, family, rule, index)
        for split, family, rule in product(SPLITS, FAMILIES, Victory)
        if family != "river" or rule is Victory.MOST
        for index in range(args.games if split == "train" else max(2, args.games // 3))
    ]
    deadline = monotonic() + args.seconds
    for serial, (split, family, rule, index) in enumerate(games):
        if serial < state["next_game"]:
            continue
        random = Random(f"ex-v4-training|{args.seed}|{split}|{family}|{rule}|{index}")
        game_rows = []
        try:
            if monotonic() >= deadline:
                raise TimeoutError
            start = start_position(family, rule, random, generation_seeds)
            for position in snapshots(start, random):
                if monotonic() >= deadline:
                    raise TimeoutError
                identity = orbit(position)
                if identity not in identities:
                    game_rows.append(training_row(position, family, split, identity, deadline))
                    identities.add(identity)
        except TimeoutError:
            print(f"Stopped before game {serial + 1}/{len(games)}. Resume with the same checkpoint.", file=stderr)
            return None
        state["rows"].extend(game_rows)
        state["next_game"] = serial + 1
        state["seed_list"] = sorted(generation_seeds)
        write_json(args.checkpoint, state)
    return state["rows"]


def ridge(rows, prior, strength, indices=None):
    """Solve the small positive definite ridge system via pivoted elimination."""
    selected = list(range(len(prior))) if indices is None else indices
    size = len(selected)
    matrix = [[0.0] * (size + 1) for _ in selected]
    for row in rows:
        all_features = [value / V4_FEATURE_SCALE for value in row["features"]]
        features = [all_features[index] for index in selected]
        residual = row["target"] - sum(weight * value for weight, value in zip(prior, all_features))
        for i, first in enumerate(features):
            for j, second in enumerate(features):
                matrix[i][j] += first * second
            matrix[i][-1] += first * residual
    for index in range(size):
        matrix[index][index] += strength
    for column in range(size):
        pivot = max(range(column, size), key=lambda row: abs(matrix[row][column]))
        matrix[column], matrix[pivot] = matrix[pivot], matrix[column]
        scale = matrix[column][column]
        matrix[column] = [value / scale for value in matrix[column]]
        for row in range(size):
            if row != column:
                factor = matrix[row][column]
                matrix[row] = [value - factor * other for value, other in zip(matrix[row], matrix[column])]
    coefficients = list(prior)
    for row, index in enumerate(selected):
        coefficients[index] += round(matrix[row][-1])
    return coefficients


def weights_for(scopes, row):
    return scopes.get(f"{row['phase']}:{row['terrain']}", scopes.get(str(row["phase"]), scopes["all"]))


def error(rows, scopes):
    return round(sum(
        abs(sum(w * x for w, x in zip(weights_for(scopes, row), row["features"])) / V4_FEATURE_SCALE
            - row["target"])
        for row in rows
    ) / len(rows), 3)


def fit(rows):
    by_rule = defaultdict(lambda: defaultdict(list))
    for row in rows:
        by_rule[row["rule"]][row["split"]].append(row)
    models, comparisons = {}, {}
    for rule in Victory:
        train, tune, test = (by_rule[rule][name] for name in SPLITS)
        if not all((train, tune, test)):
            raise ValueError(f"Incomplete dataset for {rule}.")
        prior = V4_COEFFICIENTS[rule]
        global_weights = ridge(train, prior, 0.6)
        phases = {"all": global_weights}
        terrain = phases.copy()
        pattern_names = {"anchor_access", "anchor_side_risk", "anchor_diagonal_risk", "edge_access",
                         "forced_take", "capture_choice", "pass_pressure"}
        pattern_columns = [i for i, name in enumerate(V4_FEATURE_NAMES[rule]) if name in pattern_names]
        for phase in range(3):
            phase_rows = [row for row in train if row["phase"] == phase]
            if len(phase_rows) >= 12:
                phases[str(phase)] = terrain[str(phase)] = ridge(phase_rows, global_weights, 1.5)
            for shape in ("open", "walls"):
                subset = [row for row in phase_rows if row["terrain"] == shape]
                if len(subset) >= 12:
                    terrain[f"{phase}:{shape}"] = ridge(
                        subset, phases.get(str(phase), global_weights), 1.5, pattern_columns,
                    )
        alternatives = {"global": {"all": global_weights}, "phase": phases, "geometric": terrain}
        winner = min(alternatives, key=lambda name: error(tune, alternatives[name]))
        models[rule] = alternatives[winner]
        comparisons[rule] = {
            "selected": winner,
            "tune_mae": {name: error(tune, scopes) for name, scopes in (("hand", {"all": prior}), *alternatives.items())},
            "test_mae": {name: error(test, scopes) for name, scopes in (("hand", {"all": prior}), *alternatives.items())},
        }
    return models, comparisons


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=2026112405)
    parser.add_argument("--games", type=int, default=5, help="Training games per family and rule.")
    parser.add_argument("--seconds", type=float, default=120, help="Wall limit before the next game.")
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not 2 <= args.games <= 250 or not 0 < args.seconds < float("inf"):
        parser.error("Specify 2–250 games per group and a finite positive time limit.")
    rows = collect(args)
    if rows is None:
        return 2
    weights, comparisons = fit(rows)
    counts = Counter((row["split"], row["rule"]) for row in rows)
    teachers = Counter(row["teacher"] for row in rows)
    asset = {
        "version": 5, "feature_schema": V4_FEATURE_NAMES, "license": "MIT",
        "seed": args.seed, "games_per_group": args.games, "recipe": DATA_VERSION,
        "weights": weights, "dataset_sha256": sha256(json_bytes(rows)).hexdigest(),
        "counts": {f"{split}:{rule}": count for (split, rule), count in sorted(counts.items())},
        "families": FAMILIES, "teachers": teachers, "validation": comparisons,
    }
    payload = json_bytes(asset)
    checksum = sha256(payload).hexdigest()
    payload_parts = "\n".join(f"    {payload[i:i + 96]!r}" for i in range(0, len(payload), 96))
    args.output.write_text(
        f'"""Generated by tools/train-ex-v4.py. See docs/EX_ENGINE_STRENGTHENING.md."""\n\n'
        f'SHA256 = {checksum!r}\nPAYLOAD = (\n{payload_parts}\n)\n',
        encoding="ascii", newline="\n",
    )
    print(json.dumps({"asset_sha256": checksum, **asset}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
