"""Train an experimental EX pattern asset with coherent terminal-margin teachers."""

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from functools import cache
from hashlib import sha256
from itertools import product
import json
from math import isfinite
from pathlib import Path
from random import Random
from sys import stderr
from time import monotonic, sleep

from reversi_ex.ai.bitboard import BitBoard, bit_indices
from reversi_ex.ai.evaluation import Evaluation, V4_FEATURE_SCALE
from reversi_ex.ai.ex_core import NativeExCore
from reversi_ex.ai.pattern_v6 import (
    ASSET_SCHEMA, TARGET, WEIGHT_SCALE, PatternState, pattern_kind, weighted_value,
)
from reversi_ex.ai.profiles import resolve_profile
from reversi_ex.ai.result import CandidateRange
from reversi_ex.ai.search import search_ex
from reversi_ex.domain import (
    BoardTopology, Cell, Color, Mode, Position, Victory, apply_move, count_discs, initial_position,
    legal_moves, opponent,
)
from reversi_ex.generation.dungeon import DungeonGenerationError, DungeonWorker
from reversi_ex.storage.json_files import read_json, write_json
from reversi_ex.storage.legacy_board import parse_legacy_board

ROOT = Path(__file__).resolve().parents[1]
RECIPE = 1
FAMILIES = ("small", "standard", "odd", "corners", "irregular", "sandbox", "river", "dungeon", "sparse64", "dense64")
UNSEEN_FAMILY = "bottleneck"
SPLITS = ("train", "tune", "test", "unseen")
TEACHER = replace(resolve_profile("ex", "very_hard"), engine_version="ex-v3", budget_ms=10_000)


def canonical_bytes(value) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("ascii")


def orbit(position: Position) -> str:
    """Fingerprint geometry and mover-relative stones across transformations."""
    width = position.topology.width
    cells = bytes(
        3 if wall else 0 if stone == 0 else 1 if stone == position.side_to_move else 2
        for stone, wall in zip(position.stones, position.topology.wall_mask)
    )
    rows = tuple(cells[start:start + width] for start in range(0, len(cells), width))
    transpose = tuple(bytes(column) for column in zip(*rows))
    canonical = min(
        tuple(row[::-1] for row in order) if mirror else order
        for grid in (rows, transpose) for order in (grid, grid[::-1]) for mirror in (False, True)
    )
    return sha256(bytes((len(canonical), int(position.victory is Victory.LEAST))) + b"".join(canonical)).hexdigest()


def held_out_fixtures() -> tuple[set[str], set[int]]:
    identities, seeds = set(), set()
    for path in sorted((ROOT / "tests/fixtures/exai").glob("*.json")):
        data = read_json(path)
        for row in data if isinstance(data, list) else (data,):
            position = parse_legacy_board(
                "\n".join(row["rows"]), side_to_move=Cell[row["turn"].upper()], victory=Victory(row["victory"]),
            )
            identities.add(orbit(position))
            seed = row.get("generator", {}).get("seed")
            if type(seed) is int:
                seeds.add(seed)
    return identities, seeds


def opening(width: int, height: int, mask: bytes, x: int, y: int, rule: Victory) -> Position:
    stones = bytearray(width * height)
    for offset, value in zip((0, 1, width, width + 1), (Cell.WHITE, Cell.BLACK, Cell.BLACK, Cell.WHITE)):
        stones[y * width + x + offset] = value
    return Position(BoardTopology(width, height, mask), bytes(stones), victory=rule)


def start_position(family: str, rule: Victory, random: Random, seed: int, deadline: float) -> Position:
    if family in ("small", "standard", "odd", "corners", "river"):
        mode, size = {
            "small": (Mode.NORMAL, (4, 4)), "standard": (Mode.NORMAL, (8, 8)),
            "odd": (Mode.NORMAL, (7, 9)), "corners": (Mode.CORNER_WALLS, (8, 8)),
            "river": (Mode.RIVER64, (64, 32)),
        }[family]
        return initial_position(mode, *size, victory=rule)
    if family == "dungeon":
        with DungeonWorker(12, 10, seed=seed, victory=rule) as worker:
            while (result := worker.poll()) is None:
                check_deadline(deadline)
                sleep(0.005)
            return result.position
    if family == "sandbox":
        rows = (".........", "..WB#....", "..BW#....", "....#....", "#########", "...#..BW.", "...#..WB.")
        return parse_legacy_board("\n".join(rows), victory=rule)
    if family == "sparse64":
        left, top = 22 + random.randrange(11), 22 + random.randrange(11)
        # Empty exterior and an active opening isolated by a wall ring.
        mask = bytes(
            (x in (left, left + 10) and top <= y <= top + 9)
            or (y in (top, top + 9) and left <= x <= left + 10)
            for y in range(64) for x in range(64)
        )
        return opening(64, 64, mask, left + 4, top + 4, rule)
    if family == "dense64":
        stones = bytearray(random.choices((Cell.BLACK, Cell.WHITE), k=64 * 64))
        for hole in random.sample(range(len(stones)), 25):
            stones[hole] = Cell.EMPTY
        return Position(BoardTopology(64, 64, bytes(64 * 64)), bytes(stones), victory=rule)
    if family == UNSEEN_FAMILY:
        y_open = random.randrange(2, 7)
        mask = bytes(x == 6 and y != y_open for y in range(9) for x in range(13))
        stones = bytearray(opening(13, 9, mask, 3, 4, rule).stones)
        for index, disc in zip((60, 61, 73, 74), (Cell.BLACK, Cell.WHITE, Cell.WHITE, Cell.BLACK)):
            stones[index] = disc
        return Position(BoardTopology(13, 9, mask), bytes(stones), victory=rule)
    candidates = [(x, y) for y in range(8) for x in range(10) if not (3 <= x <= 6 and 2 <= y <= 5)]
    walls = set(random.sample(candidates, 14))
    mask = bytes((x, y) in walls for y in range(8) for x in range(10))
    return opening(10, 8, mask, 4, 3, rule)


def check_deadline(deadline: float) -> None:
    if monotonic() >= deadline:
        raise TimeoutError("Teacher did not finish within its wall limit.")


def rule_utility(black_minus_white: int, side: Color, victory: Victory) -> int:
    return black_minus_white if (side is Cell.BLACK) == (victory is Victory.MOST) else -black_minus_white


def exact_utility(position: Position, deadline: float) -> int:
    """Independent immutable-domain oracle. Passes keep the original label viewpoint."""
    @cache
    def solve(board: Position) -> int:
        check_deadline(deadline)
        moves = legal_moves(board)
        if moves:
            return max(-solve(apply_move(board, move.coordinate)[0]) for move in moves)
        passed = board.with_turn(opponent(board.side_to_move))
        if legal_moves(passed):
            return -solve(passed)
        counts = count_discs(board)
        return rule_utility(counts.black - counts.white, board.side_to_move, board.victory)

    try:
        return solve(position)
    finally:
        solve.cache_clear()


def light_move(board: BitBoard, side: Color, moves: int, victory: Victory, random: Random) -> int:
    """Bound the work of the policy on huge branching factors."""
    options = list(bit_indices(moves))
    if len(options) > 12:
        options = random.sample(options, 12)
    other = opponent(side)
    best_score, best_square = None, options[0]
    for square in options:
        move = 1 << square
        flipped = board.flips(side, move)
        undo = board.make(side, move, flipped)
        enemy_mobility = board.legal(other).bit_count()
        own_mobility = board.legal(side).bit_count()
        board.unmake(undo)
        anchor = bool(board.geometry.anchors & move)
        if victory is Victory.MOST:
            score = 28 * anchor - 3 * enemy_mobility + own_mobility - flipped.bit_count()
        else:
            score = 2 * own_mobility + enemy_mobility - 3 * flipped.bit_count() - 12 * anchor
        score = 5 * score + random.randrange(10)
        if best_score is None or score > best_score:
            best_score, best_square = score, square
    return best_square


@dataclass(frozen=True, slots=True)
class Rollout:
    snapshots: tuple[tuple[bytes, Color, bool, int], ...]
    terminal_black_margin: int
    depth_counts: dict[int, int]
    light_moves: int
    prefix_moves: int


def searched_move(position: Position, depth: int, deadline: float, native: NativeExCore | None) -> tuple[int, int]:
    if native is None:
        result = search_ex(
            position, TEACHER, fixed_depth=depth, evaluation_version=3,
            candidate_range=CandidateRange.BEST_MOVE, deadline=deadline,
        )
        if not result.candidates or result.source != "search":
            raise TimeoutError("Deep teacher did not complete a useful iteration.")
        move, completed_depth, solved = result.candidates[0].move, result.depth, result.completeness == "exact"
    else:
        snapshots = []
        status = native.search_midgame(
            position, deadline=deadline, depth_limit=depth, all_candidates=False,
            on_snapshot=lambda _, completed: snapshots.append(completed), fixed=True,
        )
        if status != "complete" or not snapshots or not snapshots[-1].candidates:
            raise TimeoutError(f"Native teacher did not complete a useful iteration: {status}.")
        snapshot = snapshots[-1]
        move, completed_depth, solved = snapshot.candidates[0].move, snapshot.depth, snapshot.solved
    check_deadline(deadline)
    if completed_depth is None or (completed_depth < depth and not solved):
        raise TimeoutError("Deep teacher did not complete its target depth.")
    return position.topology.index_at(move), completed_depth


def play_out(start: Position, random: Random, teacher_depth: int, deadline: float,
             native: NativeExCore | None) -> Rollout:
    """Finish a diverse seeded game, using fixed-depth v3 where branching is tractable."""
    topology = start.topology
    board = BitBoard(start)
    stones = bytearray(start.stones)
    side = start.side_to_move
    depth_counts: Counter[int] = Counter()
    snapshots = []
    light, prefix = 0, 0
    for ply in range(board.empty.bit_count() + 1):
        check_deadline(deadline)
        moves = board.legal(side)
        opposite = board.legal(opponent(side)) if not moves else 0
        if not (moves or opposite):
            return Rollout(tuple(snapshots), board.black_count - board.white_count, dict(depth_counts), light, prefix)
        mover = side if moves else opponent(side)
        passing = mover is not side
        moves = moves or opposite
        active = board.active_area(moves | board.legal(opponent(mover)))
        active_empty = (active & board.empty).bit_count()
        snapshots.append((bytes(stones), side, passing, active_empty))
        if ply < 4 and moves.bit_count() > 1:
            square = random.choice(tuple(bit_indices(moves)))
            prefix += 1
        elif active_empty <= 100 and moves.bit_count() <= 18 and moves.bit_count() > 1:
            position = Position(topology, bytes(stones), mover, start.victory)
            square, completed_depth = searched_move(position, teacher_depth, deadline, native)
            depth_counts[completed_depth] += 1
        elif moves.bit_count() == 1:
            square = next(bit_indices(moves))
        else:
            square = light_move(board, mover, moves, start.victory, random)
            light += 1
        moved = 1 << square
        flips = board.flips(mover, moved)
        if not flips or not (moves & moved):
            raise ValueError("Teacher returned an illegal placement.")
        board.make(mover, moved, flips)
        for index in bit_indices(moved | flips):
            stones[index] = mover
        side = opponent(mover)
    raise AssertionError("A placement game must terminate within its original empty count.")


def selected_indices(rollout: Rollout) -> tuple[int, ...]:
    count = len(rollout.snapshots)
    if not count:
        return ()
    indices = {(count - 1) * percent // 100 for percent in (12, 28, 45, 62, 78, 91, 100)}
    # Retain an explicit must-pass label if the teacher game produced one.
    forced_pass = next((i for i, (_, _, passed, _) in enumerate(rollout.snapshots) if passed), None)
    if forced_pass is not None:
        indices.add(forced_pass)
    return tuple(sorted(indices))


def training_row(position: Position, split: str, family: str, game_seed: int,
                 rollout: Rollout, index: int, identity: str, deadline: float) -> dict:
    board = BitBoard(position)
    side = position.side_to_move
    legal, opposing = board.legal(side), board.legal(opponent(side))
    evaluator = Evaluation(board, position.victory, 4, legal, opposing)
    features = PatternState(position).features(side)
    features.update((-i - 1, value / V4_FEATURE_SCALE) for i, value in enumerate(
        evaluator.feature_vector(side, legal, opposing),
    ) if value)
    baseline = {
        str(version): (evaluator if version == 4 else Evaluation(
            board, position.victory, version, legal, opposing,
        )).score(side, legal, opposing)
        for version in (3, 4, 5)
    }
    _, _, passed, active_empty = rollout.snapshots[index]
    exact = active_empty <= 5
    utility = (exact_utility(position, deadline) if exact else
               rule_utility(rollout.terminal_black_margin, side, position.victory))
    capacity = board.geometry.playable.bit_count()
    check_deadline(deadline)
    return {
        "id": identity, "game_seed": game_seed, "split": split, "family": family,
        "rule": position.victory.value, "ply": index, "pass": passed,
        "phase": min(2, 3 * index // len(rollout.snapshots)), "active_empty": active_empty,
        "teacher": "exact" if exact else "rollout", "utility": utility, "playable": capacity,
        "features": {str(key): value for key, value in features.items()}, "reference": baseline,
    }


def schedule(seed: int, games: int, forbidden: set[int]):
    """Interleave splits so unfinished runs give a useful diagnostic checkpoint."""
    used = set(forbidden)
    for index, split, rule in product(range(games), SPLITS, Victory):
        if split != "train" and index >= max(2, games // 3):
            continue
        families = (UNSEEN_FAMILY,) if split == "unseen" else FAMILIES
        for family in families:
            if family == "river" and rule is Victory.LEAST:
                continue
            identity = f"exr02|{seed}|{split}|{rule}|{family}|{index}"
            random = Random(identity)
            game_seed = random.randrange(2**63)
            if family == "dungeon":
                game_seed %= 2**32
            while game_seed in used:
                game_seed = random.randrange(2**32 if family == "dungeon" else 2**63)
            used.add(game_seed)
            yield split, rule, family, game_seed


def checkpoint_config(args, excluded: set[str]) -> dict:
    config = {
        "recipe": RECIPE, "target": TARGET, "seed": args.seed, "games": args.games,
        "teacher_depth": args.teacher_depth, "game_seconds": args.game_seconds,
        "fixture_orbits_sha256": sha256(canonical_bytes(sorted(excluded))).hexdigest(),
    }
    if args.native_core is not None:
        config["teacher_native_sha256"] = sha256(args.native_core.read_bytes()).hexdigest()
    return config


def validate_dataset(state: dict, excluded: set[str], planned: dict) -> None:
    """Reject resuming from an inconsistent label, split or fixture checkpoint."""
    games = {}
    for game in state["games"]:
        seed = game["game_seed"]
        group = (game["split"], Victory(game["rule"]), game["family"])
        if seed in games or planned.get(seed) != group:
            raise ValueError("Teacher games overlap or do not match the seed schedule.")
        games[seed] = game
    identities = set(excluded)
    counts = Counter()
    for row in state["rows"]:
        seed, identity = row["game_seed"], row["id"]
        group = (row["split"], Victory(row["rule"]), row["family"])
        if (identity in identities or seed not in games or games[seed]["status"] != "complete"
                or planned[seed] != group):
            raise ValueError("Teacher row overlaps a fixture, split or unfinished game.")
        utility, playable = row["utility"], row["playable"]
        if (type(utility) is not int or type(playable) is not int or not abs(utility) <= playable <= 4096
                or not playable or row["teacher"] not in ("exact", "rollout")
                or (row["teacher"] == "exact") != (row["active_empty"] <= 5)):
            raise ValueError("Teacher row does not carry a physical terminal-margin label.")
        counts[seed] += 1
        identities.add(identity)
    if any(game["samples"] != counts[seed] for seed, game in games.items()):
        raise ValueError("Teacher game and its saved sample count disagree.")


def collect(args):
    excluded, forbidden = held_out_fixtures()
    config = checkpoint_config(args, excluded)
    state = {"config": config, "games": [], "rows": []}
    native = NativeExCore(args.native_core) if args.native_core is not None else None
    if native is not None and not native.has_midgame:
        raise ValueError("Native teacher lacks the EX midgame ABI.")
    plan = {seed: (split, rule, family) for split, rule, family, seed in schedule(args.seed, args.games, forbidden)}
    if args.checkpoint.exists():
        state = read_json(args.checkpoint)
        if state["config"] != config:
            raise ValueError("Checkpoint has different teacher, seed, fixtures or game parameters.")
        validate_dataset(state, excluded, plan)
    if args.retry_failed:
        state["games"] = [game for game in state["games"] if game["status"] == "complete"]
    finished = {row["game_seed"] for row in state["games"]}
    identities = excluded | {row["id"] for row in state["rows"]}
    if args.fit_checkpoint_only:
        if not state["rows"]:
            raise ValueError("A populated data checkpoint is required for a partial fit.")
        return state
    wall_deadline = monotonic() + args.seconds
    for seed, (split, rule, family) in plan.items():
        if seed in finished:
            continue
        game_deadline = monotonic() + args.game_seconds
        deadline = min(wall_deadline, game_deadline)
        rows = []
        game = {"game_seed": seed, "split": split, "rule": str(rule), "family": family, "status": "complete"}
        try:
            check_deadline(deadline)
            random = Random(seed)
            start = start_position(family, rule, random, seed, deadline)
            rollout = play_out(start, random, args.teacher_depth, deadline, native)
            local_ids = set(identities)
            for i in selected_indices(rollout):
                stones, side, _, _ = rollout.snapshots[i]
                position = Position(start.topology, stones, side, start.victory)
                key = orbit(position)
                if key in local_ids:
                    continue
                rows.append(training_row(position, split, family, seed, rollout, i, key, deadline))
                local_ids.add(key)
            game.update(depth_counts={str(k): v for k, v in rollout.depth_counts.items()},
                        light_moves=rollout.light_moves, prefix_moves=rollout.prefix_moves,
                        placements=len(rollout.snapshots), samples=len(rows))
        except (TimeoutError, DungeonGenerationError) as error:
            if monotonic() >= wall_deadline:
                print(f"Stopped after {len(state['games'])} games. Continue from {args.checkpoint}.", file=stderr)
                return None
            game.update(status="timeout" if isinstance(error, TimeoutError) else "generation_error",
                        samples=0, reason=type(error).__name__)
            rows.clear()
        state["games"].append(game)
        state["rows"].extend(rows)
        identities.update(row["id"] for row in rows)
        write_json(args.checkpoint, state)
    validate_dataset(state, excluded, plan)
    return state


@dataclass(frozen=True, slots=True)
class Example:
    rule: Victory
    split: str
    source: str
    family: str
    game_seed: int
    target: float
    features: dict[int, float]
    references: tuple[float, ...]


def examples(rows: list[dict]) -> list[Example]:
    return [
        Example(Victory(row["rule"]), row["split"], row["teacher"], row["family"], row["game_seed"],
                row["utility"] / row["playable"],
                {int(key): value for key, value in row["features"].items()},
                tuple(row["reference"][str(version)] for version in (3, 4, 5)))
        for row in rows
    ]


def calibrate(rows: list[Example], index: int) -> float:
    denominator = sum(row.references[index] ** 2 for row in rows)
    return 0.0 if not denominator else sum(row.references[index] * row.target for row in rows) / denominator


def feature_set(key: int, form: str) -> bool:
    if form == "global":
        return key < 0
    if form == "local":
        return key >= 0
    if form == "hybrid-lines":
        return key < 0 or pattern_kind(key) == 1
    return True


def ridge(rows: list[Example], form: str, penalty: float, deadline: float) -> dict[int, int]:
    """Coordinate-descent ridge against sparse signed frequencies."""
    columns = defaultdict(list)
    for index, row in enumerate(rows):
        if index % 64 == 0:
            check_deadline(deadline)
        for key, value in row.features.items():
            if feature_set(key, form):
                columns[key].append((index, value))
    active = {
        key: (tuple(values), sum(value ** 2 for _, value in values) + (0.1 if key < 0 else penalty))
        for key, values in sorted(columns.items()) if len(values) >= (1 if key < 0 else 3)
    }
    residual = [row.target for row in rows]
    weights = dict.fromkeys(active, 0.0)
    for _ in range(36):
        check_deadline(deadline)
        for key, (values, denominator) in active.items():
            delta = (sum(residual[index] * value for index, value in values)
                     - weights[key] * (0.1 if key < 0 else penalty)) / denominator
            weights[key] += delta
            for index, value in values:
                residual[index] -= delta * value
    return {key: round(value * WEIGHT_SCALE) for key, value in weights.items() if round(value * WEIGHT_SCALE)}


def mae(rows, predict):
    return round(sum(abs(predict(row) - row.target) for row in rows) / len(rows), 6) if rows else None


def fit(state: dict, checkpoint: Path, seconds: float):
    data = examples(state["rows"])
    signature = sha256(canonical_bytes(state["rows"])).hexdigest()
    saved = {"recipe": RECIPE, "dataset": signature, "candidates": {}}
    if checkpoint.exists():
        saved = read_json(checkpoint)
        if saved.get("dataset") != signature or saved.get("recipe") != RECIPE:
            raise ValueError("Fit checkpoint refers to another dataset or recipe.")
    deadline = monotonic() + seconds

    def train(rule, name, rows, form, penalty):
        identity = f"{rule}:{name}"
        cached = saved["candidates"].get(identity)
        if cached is not None:
            return {int(key): weight for key, weight in cached.items()}
        weights = ridge(rows, form, penalty, deadline)
        saved["candidates"][identity] = {str(key): weight for key, weight in weights.items()}
        write_json(checkpoint, saved)
        return weights

    models = {}
    reports = {}
    for rule in Victory:
        rows = {split: [row for row in data if row.rule is rule and row.split == split] for split in SPLITS}
        if not all(rows.values()):
            raise ValueError(f"Insufficient D0 data for {rule}.")
        forms = ("global", "local", "hybrid", "hybrid-lines")
        candidates = {f"{name}:{penalty:g}": train(rule, f"{name}:{penalty:g}", rows["train"], name, penalty)
                      for name in forms for penalty in (0.0125, 0.06)}
        predictions = {name: (lambda row, weights=weights: weighted_value(row.features, weights))
                       for name, weights in candidates.items()}
        for i, version in enumerate((3, 4, 5)):
            scale = calibrate(rows["train"], i)
            predictions[f"cal-v{version}"] = lambda row, index=i, factor=scale: max(
                -1.0, min(1.0, factor * row.references[index]),
            )
        selected = min(candidates, key=lambda name: (mae(rows["tune"], predictions[name]), name))
        models[rule] = {key: weight for key, weight in candidates[selected].items()}
        form, penalty = selected.split(":")
        by_family = defaultdict(set)
        for row in rows["train"]:
            by_family[row.family].add(row.game_seed)
        half_seeds = {seed for group in by_family.values() for seed in sorted(group)[:max(1, len(group) // 2)]}
        variants = {
            "fewer_games": [row for row in rows["train"] if row.game_seed in half_seeds],
            "exact_only": [row for row in rows["train"] if row.source == "exact"],
            "rollout_only": [row for row in rows["train"] if row.source == "rollout"],
        }
        ablation = {}
        for name, subset in variants.items():
            if subset:
                weights = train(rule, name + ":" + selected, subset, form, float(penalty))
                ablation[name] = {
                    "train_rows": len(subset),
                    "tune_mae": mae(rows["tune"], lambda row: weighted_value(row.features, weights)),
                }
        reports[rule] = {
            "selected": selected,
            "tune_ablations": ablation,
            "mae": {
                split: {name: mae(rows[split], predict) for name, predict in predictions.items()}
                for split in ("tune", "test", "unseen")
            },
            "selected_by_teacher": {
                f"{split}:{source}": mae([row for row in rows[split] if row.source == source], predictions[selected])
                for split in ("test", "unseen") for source in ("exact", "rollout")
            },
        }
    return models, reports


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=2026112502)
    parser.add_argument("--games", type=int, default=3, help="Teacher games per training family and rule.")
    parser.add_argument("--seconds", type=float, default=100, help="Collection wall limit per invocation.")
    parser.add_argument("--game-seconds", type=float, default=8, help="Cap on any one teacher game.")
    parser.add_argument("--teacher-depth", type=int, default=3, choices=(3, 4, 5))
    parser.add_argument("--native-core", type=Path, help="Use this validated v3-compatible native teacher DLL/SO.")
    parser.add_argument("--fit-seconds", type=float, default=90, help="Fitting wall limit per invocation.")
    parser.add_argument("--retry-failed", action="store_true",
                        help="Reattempt games with no labels from a previous timeout or generation failure.")
    parser.add_argument("--fit-checkpoint-only", action="store_true",
                        help="Fit a populated checkpoint without generating more games; all splits must be present.")
    parser.add_argument("--checkpoint", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    fit_checkpoint = args.checkpoint.with_name(args.checkpoint.name + ".fit.json")
    limits = args.seconds, args.game_seconds, args.fit_seconds
    if (not 2 <= args.games <= 300 or not all(isfinite(limit) and limit > 0 for limit in limits)
            or args.output.resolve() in (args.checkpoint.resolve(), fit_checkpoint.resolve())):
        parser.error("Use different output/checkpoint files, 2–300 games and finite positive time limits.")
    state = collect(args)
    if state is None:
        return 2
    if args.retry_failed or args.fit_checkpoint_only:
        tag = sha256(canonical_bytes(state["rows"])).hexdigest()[:16]
        fit_checkpoint = args.checkpoint.with_name(f"{args.checkpoint.name}.{tag}.fit.json")
    try:
        models, reports = fit(state, fit_checkpoint, args.fit_seconds)
    except TimeoutError:
        print(f"Stopped during fitting. Continue from {fit_checkpoint}.", file=stderr)
        return 2
    counts = Counter(f"{row['split']}:{row['rule']}" for row in state["rows"])
    teachers = Counter(row["teacher"] for row in state["rows"])
    depths = Counter()
    for game in state["games"]:
        depths.update(game.get("depth_counts", {}))
    model = {
        "schema": ASSET_SCHEMA, "weight_scale": WEIGHT_SCALE, "license": "MIT", "target": TARGET,
        "config": state["config"], "dataset_sha256": sha256(canonical_bytes(state["rows"])).hexdigest(),
        "weights": models, "validation": reports, "counts": counts, "teachers": teachers, "depth_counts": depths,
        "game_statuses": Counter(game["status"] for game in state["games"]),
        "phase_counts": Counter(str(row["phase"]) for row in state["rows"]),
        "family_counts": Counter(row["family"] for row in state["rows"]),
        "forced_passes": sum(row["pass"] for row in state["rows"]),
        "teacher_policy": {
            "search_profile": "ex-v3", "minimum_target_depth": args.teacher_depth,
            "wide_move_sample_limit": 12, "maximum_search_branching": 18,
            "maximum_search_active_empties": 100, "exact_active_empties": 5,
        },
    }
    if args.fit_checkpoint_only:
        model["scheduled_games"] = sum(1 for _ in schedule(args.seed, args.games, held_out_fixtures()[1]))
        model["attempted_games"] = len(state["games"])
    payload = canonical_bytes(model)
    # Reuse the established durable-write path instead of exposing a partial asset.
    write_json(args.output, model)
    # The on-disk file is the product of write_json, whose formatting differs from the canonical dataset digest.
    print(json.dumps({"asset_sha256": sha256(args.output.read_bytes()).hexdigest(),
                      "canonical_sha256": sha256(payload).hexdigest(),
                      **{key: value for key, value in model.items() if key != "weights"}}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
