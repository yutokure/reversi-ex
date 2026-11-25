"""Collect one all-move comparison per independent seeded game for EXRR screening."""

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
from random import Random
from runpy import run_path
from time import monotonic

from reversi_ex.ai.bitboard import BitBoard
from reversi_ex.ai.evaluation import Evaluation
from reversi_ex.ai.ex_core import NativeExCore
from reversi_ex.ai.pattern_v6 import feature_values
from reversi_ex.domain import BoardTopology, Cell, Position, Victory, apply_move, legal_moves, opponent, resolve_turn
from reversi_ex.storage.json_files import read_json, write_json
from reversi_ex.storage.legacy_board import parse_legacy_board, serialize_legacy_board

train = run_path(str(Path(__file__).with_name("train-ex-pattern.py")))
FAMILIES = ("small", "standard", "odd", "corners", "irregular", "sandbox")


def random_root(family, rule, seed, stage, split, deadline):
    rng = Random(seed)
    if family in ("odd", "small", "corners", "sandbox") and split == "tune":
        # Fixed nonstandard terrains in training cannot be reused in tuning.
        family = "irregular"
    position = train["start_position"](family, rule, rng, seed, deadline)
    target = 5 if stage == "end" else max(7, len(legal_moves(position)) + int(position.stones.count(0) * 0.58))
    while True:
        train["check_deadline"](deadline)
        position = resolve_turn(position).position
        moves = legal_moves(position)
        active_empty = BitBoard(position).empty.bit_count()
        if active_empty <= target and len(moves) >= 2:
            return family, position
        if not moves or active_empty < 3:
            return None
        position = apply_move(position, rng.choice(moves).coordinate)[0]


def cheap_features(evaluator, side, own_moves, other_moves):
    """Seven scaled features from existing bitsets. The turn/parity terms can represent tempo."""
    board = evaluator.board
    own, other = board.discs(side)
    own_n, other_n = own_moves.bit_count(), other_moves.bit_count()
    empty = (board.empty & evaluator.active).bit_count()
    phase = 1 - empty / max(1, evaluator.capacity)
    anchors = board.geometry.anchors
    a, b = (own & anchors).bit_count(), (other & anchors).bit_count()
    material = board.black_count - board.white_count
    if side == Cell.WHITE:
        material = -material
    return ((own_n - other_n) / (4 + own_n + other_n), (a - b) / (2 + a + b),
            phase * (1 if empty % 2 else -1), float(not other_n),
            (1 / (1 + other_n)) - (1 / (1 + own_n)),
            phase * phase * material / (8 + abs(material)),
            ((own_moves & anchors).bit_count() - (other_moves & anchors).bit_count()) / (1 + anchors.bit_count()))


def features(root, move, evaluator):
    """Measure the child with the root's v3 context, including pass normalization."""
    child = apply_move(root, move)[0]
    resolved = resolve_turn(child)
    board = evaluator.board
    side = root.side_to_move
    bit = 1 << root.topology.index_at(move)
    undo = board.make(side, bit, board.flips(side, bit))
    try:
        leaf = resolved.position
        mover = leaf.side_to_move
        sign = 1 if mover == side else -1
        own, other = board.legal(mover), board.legal(opponent(mover))
        raw = sign * evaluator.score(mover, own, other)
        cheap = {str(i): sign * v for i, v in enumerate(cheap_features(evaluator, mover, own, other))}
        values = {str(k): sign * v for k, v in feature_values(leaf).items()}
    finally:
        board.unmake(undo)
    return {"move": move, "child_orbit": train["orbit"](child), "child_turn": child.side_to_move.name,
            "pass": resolved.passed is not None, "terminal": resolved.result is not None,
            "v3": raw, "features": values, "cheap": cheap}


def compare(core, root, stage, deadline):
    source_turn = root.side_to_move
    resolution = resolve_turn(root)
    if resolution.result is not None:
        return None
    root = resolution.position
    board = BitBoard(root)
    ev = Evaluation(board, root.victory, 3, board.legal(Cell.BLACK), board.legal(Cell.WHITE))
    candidates = {m.coordinate: features(root, m.coordinate, ev) for m in legal_moves(root)}
    start = monotonic()
    if stage == "end":
        scores = {m: -train["exact_utility"](apply_move(root, m)[0], deadline) for m in candidates}
        quality, scale, depth = "A", "rule-disc-margin", None
    else:
        snapshots = []
        status = core.search_midgame(root, deadline=deadline, depth_limit=5, all_candidates=True,
                                     fixed=True, on_snapshot=lambda _, snapshot: snapshots.append(snapshot))
        if status != "complete" or not snapshots or snapshots[-1].depth != 5:
            raise TimeoutError("depth-five teacher incomplete")
        snapshot = snapshots[-1]
        # Never compare heuristic points with proven margins or terminal bounds.
        if any(c.terminal or c.solved for c in snapshot.candidates):
            return None
        scores = {c.move: c.utility for c in snapshot.candidates}
        quality, scale, depth = "C", "v3-fixed-depth-points", 5
    elapsed = (monotonic() - start) * 1000
    if scores.keys() != candidates.keys():
        raise ValueError("Teacher did not complete the full root.")
    for move, row in candidates.items():
        score = scores[move]
        row.update(teacher_score=score, loss=max(scores.values()) - score,
                   rank=1 + sum(other > score for other in scores.values()),
                   # Distinct utility and physical margin even in minority play.
                   root_disc_margin=(score if root.victory is Victory.MOST else -score) if quality == "A" else None)
    return {"rule": root.victory.value, "turn": root.side_to_move.name, "source_turn": source_turn.name,
            "root_pass": resolution.passed is not None, "perspective": "normalized-mover",
            "playable": board.geometry.playable.bit_count(),
            "root": serialize_legacy_board(root).splitlines(), "orbit": train["orbit"](root),
            "quality": quality, "scale": scale, "depth": depth, "teacher_ms": elapsed,
            "bound": "exact" if quality == "A" else "full-width-at-depth",
            "uncertainty": "solved" if quality == "A" else "unknown-beyond-horizon",
            "candidates": list(candidates.values())}


def remote_wall_trial(root, candidate, totals):
    # Keep the entire 5x5 area around the move unchanged. Removing a distant
    # empty square preserves these local motifs but can alter later options.
    mover = root.side_to_move
    move = tuple(candidate["move"])
    width = root.topology.width
    for i, cell in enumerate(root.stones):
        if cell or root.topology.wall_mask[i]:
            continue
        x, y = i % width, i // width
        if max(abs(x - move[0]), abs(y - move[1])) <= 2:
            continue
        mask = bytearray(root.topology.wall_mask)
        mask[i] = 1
        geometry = BoardTopology(width, root.topology.height, bytes(mask))
        altered = Position(geometry, root.stones, mover, root.victory)
        if move not in {m.coordinate for m in legal_moves(altered)}:
            continue
        utility = -train["exact_utility"](apply_move(altered, move)[0], monotonic() + 8)
        totals["remote_wall_pairs"] += 1
        totals["remote_wall_changed"] += utility != candidate["teacher_score"]
        totals["remote_wall_utility_shift"] += abs(utility - candidate["teacher_score"])
        return


def audit(groups):
    """Compare a light finishing policy with independent exact children."""
    totals = Counter()
    for group in groups:
        if group["status"] != "complete" or group["quality"] != "A" or group["split"] != "tune":
            continue
        root = parse_legacy_board("\n".join(group["root"]), side_to_move=Cell[group["turn"]],
                                  victory=Victory(group["rule"]))
        side = root.side_to_move
        exact_best = max(c["teacher_score"] for c in group["candidates"])
        other = root.with_turn(opponent(side))
        if legal_moves(other):
            totals["both_turns_legal"] += 1
            other_value = train["exact_utility"](other, monotonic() + 8)
            totals["tempo_nonzero"] += other_value != -exact_best
        policy = []
        rng = Random(group["seed"])
        for candidate in group["candidates"]:
            remote_wall_trial(root, candidate, totals)
            child = apply_move(root, tuple(candidate["move"]))[0]
            board = BitBoard(child)
            mover = resolve_turn(child).position.side_to_move
            own, opposing = board.legal(mover), board.legal(opponent(mover))
            evaluator = Evaluation(board, root.victory, 3, own, opposing)
            raw = evaluator.score(mover, own, opposing) * (1 if mover == side else -1)
            totals["context_changed"] += raw != candidate["v3"]
            while True:
                legal = board.legal(mover)
                if not legal:
                    mover = opponent(mover)
                    legal = board.legal(mover)
                    if not legal:
                        break
                bit = 1 << train["light_move"](board, mover, legal, root.victory, rng)
                board.make(mover, bit, board.flips(mover, bit))
                mover = opponent(mover)
            y = train["rule_utility"](board.black_count - board.white_count, side, root.victory)
            error = abs(y - candidate["teacher_score"])
            totals["children"] += 1
            totals["wrong_outcome"] += bool(error)
            totals["abs_error"] += error
            policy.append(y)
        picked = max(range(len(policy)), key=lambda i: policy[i])
        totals["roots"] += 1
        totals["policy_move_regret"] += group["candidates"][picked]["loss"]
    print(json.dumps(dict(totals), sort_keys=True))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native-core", required=True, type=Path)
    parser.add_argument("--checkpoint", required=True, type=Path)
    parser.add_argument("--seed", default=2026112532, type=int)
    parser.add_argument("--blocks", type=int, default=16)
    parser.add_argument("--seconds", type=float, default=300)
    parser.add_argument("--audit", action="store_true", help="Audit a completed checkpoint against exact children.")
    args = parser.parse_args()
    if args.blocks < 1 or not 0 < args.seconds < float("inf"):
        parser.error("Positive blocks and time required.")
    excluded, forbidden_seeds = train["held_out_fixtures"]()
    plan = {"seed": args.seed, "recipe": 2, "blocks": args.blocks,
            "core": sha256(args.native_core.read_bytes()).hexdigest(),
            "fixtures": sha256(train["canonical_bytes"](sorted(excluded))).hexdigest()}
    data = read_json(args.checkpoint) if args.checkpoint.exists() else {"plan": plan, "games": []}
    if data["plan"] != plan:
        raise ValueError("Checkpoint has a different source, split or plan.")
    core = NativeExCore(args.native_core)
    rows = data["games"]
    done = {r["seed"] for r in rows}
    seen = {split: set() for split in ("train", "tune")}
    for row in rows:
        if row["status"] == "complete":
            seen[row["split"]].update([row["orbit"], *(c["child_orbit"] for c in row["candidates"])])
    if seen["train"] & seen["tune"] or excluded & (seen["train"] | seen["tune"]):
        raise ValueError("Checkpoint crosses evaluation partitions.")
    deadline = monotonic() + args.seconds
    for block in range(args.blocks):
        for family_index, family in enumerate(FAMILIES):
            for rule in Victory:
                split = "tune" if block % 4 == 3 else "train"
                stage = "mid" if (block // 4 + family_index + block % 4) % 2 else "end"
                seed = Random(f"exrr01|{args.seed}|{block}|{family}|{rule}").randrange(2**63)
                if seed in done:
                    continue
                if seed in forbidden_seeds:
                    raise ValueError("Seed belongs to evaluation fixtures.")
                if monotonic() >= deadline:
                    print("Collection paused. Resume with the same checkpoint.")
                    return 2
                row = dict(seed=seed, split=split, stage=stage, family=family, status="ineligible")
                local_deadline = min(deadline, monotonic() + 8)
                try:
                    generated = random_root(family, rule, seed, stage, split, local_deadline)
                    if generated:
                        actual_family, position = generated
                        result = compare(core, position, stage, local_deadline)
                        if result:
                            ids = {result["orbit"], *(c["child_orbit"] for c in result["candidates"])}
                            if not ids & excluded and not ids & (seen["train"] | seen["tune"]):
                                seen[split].update(ids)
                                row.update(result, status="complete", family=actual_family)
                            else:
                                row["status"] = "duplicate"
                except TimeoutError:
                    if monotonic() >= deadline:
                        return 2
                    row["status"] = "timeout"
                rows.append(row)
                # One atomic checkpoint per twelve games; the last block is also durable.
                if len(rows) % (2 * len(FAMILIES)) == 0:
                    write_json(args.checkpoint, data)
    write_json(args.checkpoint, data)
    if args.audit:
        audit(rows)
    print(json.dumps({"games": len(rows), "roots": sum(r["status"] == "complete" for r in rows)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
