"""Compare frozen v6 builds on seeded terrain roots at production time budgets."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
from random import Random
from runpy import run_path
from time import monotonic
from unittest.mock import patch

from reversi_ex.ai import native_search
from reversi_ex.ai.bitboard import BitBoard, bit_indices
from reversi_ex.ai.ex_core import NativeExCore
from reversi_ex.ai.profiles import resolve_profile
from reversi_ex.ai.result import CandidateRange
from reversi_ex.ai.search import SearchMetrics, search_ex
from reversi_ex.domain import BoardTopology, Cell, Position, Victory, apply_move, opponent
from reversi_ex.storage.json_files import read_json, write_json

generator = run_path(str(Path(__file__).with_name("train-ex-pattern.py")))
benchmark = run_path(str(Path(__file__).with_name("benchmark-exai.py")))
FAMILIES = ("river", "dungeon", "irregular", "odd", "sparse64", "dense64")
SEED = 2026112577


def trajectory(family, attempt=0):
    label = f"exrr-terrain|{SEED}|{family}"
    if attempt:
        label += f"|late-retry-{attempt}"
    seed = int.from_bytes(sha256(label.encode()).digest()[:4], "big")
    rng = Random(seed)
    rule = Victory.LEAST if family in ("odd", "sparse64", "dungeon") else Victory.MOST
    if family == "dense64":
        stones = bytes(rng.choices((Cell.EMPTY, Cell.BLACK, Cell.WHITE), weights=(16, 42, 42), k=4096))
        start = Position(BoardTopology(64, 64, bytes(4096)), stones, victory=rule)
    else:
        start = generator["start_position"](family, rule, rng, seed, monotonic() + 20)
    board = BitBoard(start)
    stones = bytearray(start.stones)
    side = start.side_to_move
    roots = {}
    initial_area = board.active_area(board.legal(Cell.BLACK) | board.legal(Cell.WHITE))
    river_mid_ply = (board.empty & initial_area).bit_count() // 3
    for ply in range(board.empty.bit_count() + 1):
        moves = board.legal(side)
        if not moves:
            side = opponent(side)
            moves = board.legal(side)
        if not moves:
            break
        active = board.active_area(moves | board.legal(opponent(side)))
        empties = (active & board.empty).bit_count()
        if moves.bit_count() >= 2:
            # The dense arbitrary start already contains several hundred legal moves.
            stage = "mid" if ply >= (0 if family == "dense64" else 16) and empties >= 12 else None
            if family == "river" and ply >= river_mid_ply and empties > 12:
                stage = "active-middle"
            if 2 <= empties <= 4:
                stage = "late"
            if stage and stage not in roots:
                roots[stage] = (Position(start.topology, bytes(stones), side, rule), ply, empties)
        if "late" in roots:
            break
        square = rng.choice(tuple(bit_indices(moves)))
        bit = 1 << square
        flips = board.flips(side, bit)
        board.make(side, bit, flips)
        for cell in bit_indices(flips | bit):
            stones[cell] = side
        side = opponent(side)
    return seed, roots


def request(core, root, budget):
    profile = resolve_profile("ex", "master" if budget == 6000 else "very_hard")
    if profile.budget_ms != budget:
        raise ValueError("Unexpected product budget.")
    metrics = SearchMetrics()
    begin = monotonic()
    with patch.object(native_search, "available_core", return_value=core):
        result = search_ex(root, profile, candidate_range=CandidateRange.BEST_MOVE,
                           deadline=begin + budget / 1000, metrics=metrics)
    return {"move": result.candidates[0].move if result.candidates else None,
            "depth": result.depth, "status": result.status, "source": result.source,
            "backend": result.backend, "policy": result.search_policy, "asset": result.asset_id,
            "value_kind": result.value_kind, "score": result.score, "completed_ms": metrics.completed_ms,
            "nodes": metrics.nodes, "total_ms": (monotonic() - begin) * 1000}


def mid_teacher(core, root, turns):
    # Iteratively finish every legal sibling at a common depth.
    # On timeout use only the last complete full-width iteration. Fixed-depth points never claim physical stone regret.
    snapshots = []
    start = monotonic()
    goal = max((v["depth"] or 0) for v in turns.values()) + 1
    status = core.search_midgame(root, deadline=start + 8, depth_limit=goal, fixed=False, all_candidates=True,
                                 on_snapshot=lambda _, snap: snapshots.append(snap))
    if not snapshots:
        return {"status": status, "scope": "none", "seconds": monotonic() - start}
    snap = snapshots[-1]
    if snap.solved and all(line.solved and line.terminal for line in snap.candidates):
        scale = "rule-disc-margin"
        vals = {c.move: c.utility - (8192 if c.utility > 0 else -8192 if c.utility < 0 else 0)
                for c in snap.candidates}
    elif not any(c.terminal for c in snap.candidates):
        scale = "v3-points"
        vals = {c.move: c.utility for c in snap.candidates}
    else:
        return {"status": status, "scope": "mixed", "depth": snap.depth, "seconds": monotonic() - start}
    return {"status": status, "scope": "full", "scale": scale, "depth": snap.depth, "goal": goal,
            "seconds": monotonic() - start, "moves": {benchmark["notation"](m): v for m, v in vals.items()}}


def compare_choices(core, root, turns, teacher):
    """Verify differing selected moves more deeply under their common root context."""
    choices = sorted({tuple(r["move"]) for r in turns.values() if r["move"] is not None})
    # For huge branching factors the all-moves teacher can complete only a
    # shallow depth. Challenge the selected move with its two top alternatives.
    dense_challenge = len(teacher.get("moves", {})) >= 256
    if dense_challenge:
        ordered = sorted(teacher["moves"].items(), key=lambda pair: (-pair[1], pair[0]))
        alternatives = [benchmark["coordinates"](m) for m, _ in ordered if benchmark["coordinates"](m) not in choices]
        choices.extend(alternatives[:2])
    if len(choices) < 2:
        return None
    board = BitBoard(root)
    active = board.active_area(board.legal(Cell.BLACK) | board.legal(Cell.WHITE))
    goal = max(r["depth"] for r in turns.values() if r["depth"])
    start = monotonic()
    by_move = {}
    for move in choices:
        child = apply_move(root, move)[0]
        child_board = BitBoard(child)
        # v3 phase, stability and frozen margin depend on root context.
        area = child_board.active_area(child_board.legal(Cell.BLACK) | child_board.legal(Cell.WHITE))
        if area != active:
            return {"scope": "incomparable-context"}
        values = {}

        def receive(_, snap):
            if snap.candidates and not snap.candidates[0].terminal:
                # Raw native best utilities use the normalized mover.
                values[snap.depth] = snap.utility if snap.passed else -snap.utility

        core.search_midgame(child, deadline=monotonic() + 4, depth_limit=goal, fixed=False,
                            all_candidates=False, on_snapshot=receive)
        by_move[benchmark["notation"](move)] = values
    shared = set.intersection(*(set(values) for values in by_move.values()))
    if not shared:
        return {"scope": "uncomputed"}
    depth = max(shared)
    return {"scope": "selected-and-two-alternatives" if dense_challenge else "selected-moves-only",
            "scale": "v3-points", "depth": 1 + depth,
            "seconds": monotonic() - start, "moves": {m: v[depth] for m, v in by_move.items()}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--checkpoint", type=Path, required=True)
    args = parser.parse_args()
    plan = {"recipe": 1, "seed": SEED, "baseline": sha256(args.baseline.read_bytes()).hexdigest(),
            "candidate": sha256(args.candidate.read_bytes()).hexdigest()}
    state = read_json(args.checkpoint) if args.checkpoint.exists() else {"plan": plan, "cases": {}}
    if state["plan"] != plan:
        raise ValueError("Different seed or builds in checkpoint.")
    cores = {"old": NativeExCore(args.baseline), "new": NativeExCore(args.candidate)}
    for index, family in enumerate(FAMILIES):
        original_seed, roots = trajectory(family)
        stages = ("mid", "active-middle", "late") if family == "river" else ("mid", "late")
        for stage in stages:
            case = f"{family}-{stage}"
            if case in state["cases"]:
                continue
            seed = original_seed
            missing_seeds = []
            if stage == "late" and stage not in roots:
                # Predetermined eligibility rule. Choose a replacement before
                # either engine is queried; retain each unsuitable game seed.
                missing_seeds.append(seed)
                for attempt in range(1, 9):
                    seed, replacement = trajectory(family, attempt)
                    if stage in replacement:
                        roots[stage] = replacement[stage]
                        break
                    missing_seeds.append(seed)
            if stage not in roots:
                state["cases"][case] = {"status": "no-eligible-root", "seed": seed,
                                        "ineligible_seeds": missing_seeds}
                write_json(args.checkpoint, state)
                continue
            root, ply, empties = roots[stage]
            turns = {}
            for budget in (2400, 6000):
                order = ("old", "new") if (index + (budget == 6000)) % 2 == 0 else ("new", "old")
                for name in order:
                    turns[f"{name}-{budget}"] = request(cores[name], root, budget)
            if stage == "late":
                oracle = benchmark["reference_utilities"](root)
                teacher = {"scope": "full", "scale": "rule-disc-margin", "independent": True,
                           "moves": {benchmark["notation"](m): v for m, v in oracle.items()}}
            else:
                teacher = mid_teacher(cores["old"], root, turns)
            record = {"family": family, "stage": stage, "seed": seed, "ineligible_seeds": missing_seeds, "hash": root.position_hash,
                      "ply": ply, "active_empties": empties, "rule": root.victory.value,
                      "turn": root.side_to_move.name, "legal": BitBoard(root).legal(root.side_to_move).bit_count(),
                      "runs": turns, "teacher": teacher}
            if stage != "late":
                record["restricted_teacher"] = compare_choices(cores["old"], root, turns, teacher)
            state["cases"][case] = record
            write_json(args.checkpoint, state)
            print(case, {k: (v["move"], v["depth"]) for k, v in turns.items()},
                  teacher.get("scale"), teacher.get("depth"), flush=True)


if __name__ == "__main__":
    main()
