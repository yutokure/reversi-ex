"""Bounded RX05 profile timings and paired 4×4 evaluator comparison.

Run from the repository root with PYTHONPATH=src and the project Python.
"""

import argparse
from dataclasses import replace
from functools import cache
import platform
from random import Random
from statistics import median
from time import perf_counter

from reversi_ex.ai.profiles import DifficultyId, resolve_profile
from reversi_ex.ai.search import search_ex
from reversi_ex.domain import Cell, Mode, Victory, apply_move, initial_position, legal_moves, resolve_turn
from reversi_ex.domain.modes import assemble_dungeon_position
from reversi_ex.storage.legacy_board import parse_legacy_board


def seeded_prefix(position, seed, placements):
    rng = Random(seed)
    for _ in range(placements):
        turn = resolve_turn(position)
        if turn.result is not None:
            break
        position, _ = apply_move(turn.position, rng.choice(legal_moves(turn.position)).coordinate)
    return position


def measure(label, position, difficulty):
    profile = resolve_profile("ex", difficulty)
    started = perf_counter()
    result = search_ex(position, profile)
    elapsed = 1000 * (perf_counter() - started)
    normalized = resolve_turn(position).position
    legal = {move.coordinate for move in legal_moves(normalized)}
    found = {candidate.move for candidate in result.candidates}
    if result.depth is not None and found != legal:
        raise RuntimeError(f"Incomplete candidate set for {label} at depth {result.depth}")
    if not found or not found <= legal:
        raise RuntimeError(f"Missing or illegal candidate for {label}")
    print(f"{label:14} {position.side_to_move.name:5} {difficulty:9} "
          f"{elapsed:8.1f}/{profile.budget_ms:4} ms depth={result.depth!s:>4} "
          f"{result.status:8} {len(found):2} candidates", flush=True)
    return elapsed


@cache
def exact_utility(position, perspective):
    """Exhaustive fixed-perspective solver, used only on 4×4 late games."""
    turn = resolve_turn(position)
    if turn.result is not None:
        counts = turn.result.counts
        difference = counts.black - counts.white
        value = difference if perspective is Cell.BLACK else -difference
        return value if position.victory is Victory.MOST else -value
    values = (
        exact_utility(apply_move(turn.position, move.coordinate)[0], perspective)
        for move in legal_moves(turn.position)
    )
    return max(values) if turn.position.side_to_move is perspective else min(values)


def compare_evaluators(seed):
    old = replace(resolve_profile("ex", "easy"), engine_version="ex-v1")
    new = resolve_profile("ex", "easy")
    for victory in Victory:
        opening = initial_position(width=4, height=4, victory=victory)
        losses = {p.engine_version: [] for p in (old, new)}
        paired_utility = []
        for index in range(6):
            position = seeded_prefix(opening, seed + index, 4 + index % 2)
            for side in (Cell.BLACK, Cell.WHITE):
                current = position.with_turn(side)
                if len(legal_moves(current)) < 2:
                    continue
                best = exact_utility(current, side)
                for profile in (old, new):
                    result = search_ex(current, profile)
                    if result.status != "complete" or (result.depth != 2 and result.completeness != "exact"):
                        raise RuntimeError("The comparison requires a completed depth of two placements")
                    child, _ = apply_move(current, result.candidates[0].move)
                    losses[profile.engine_version].append(best - exact_utility(child, side))

            # Both versions play each fixed late opening, swapping seats.
            for new_color in (Cell.BLACK, Cell.WHITE):
                current = position
                while (turn := resolve_turn(current)).result is None:
                    profile = new if turn.position.side_to_move is new_color else old
                    move = search_ex(turn.position, profile).candidates[0].move
                    current, _ = apply_move(turn.position, move)
                paired_utility.append(exact_utility(current, new_color))
        for version, samples in losses.items():
            print(f"{victory:5} {version} depth=2 optimal={samples.count(0)}/{len(samples)} "
                  f"total utility loss={sum(samples)}")
        wins = sum(value > 0 for value in paired_utility)
        losses_count = sum(value < 0 for value in paired_utility)
        print(f"{victory:5} paired v2 vs v1 W/D/L={wins}/{paired_utility.count(0)}/{losses_count}, "
              f"total utility={sum(paired_utility):+d}", flush=True)
        exact_utility.cache_clear()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=5886)
    parser.add_argument("--comparison-only", action="store_true", help="Skip real-time profile measurements.")
    args = parser.parse_args()
    print(f"{platform.platform()}, {platform.processor()}, Python {platform.python_version()}, seed={args.seed}")
    compare_evaluators(args.seed)
    if args.comparison_only:
        return

    standard = seeded_prefix(initial_position(), args.seed, 16)
    for difficulty in DifficultyId:
        for side in (Cell.BLACK, Cell.WHITE):
            measure("normal 8x8", standard.with_turn(side), difficulty)

    dungeon = assemble_dungeon_position(
        9, 11, [[(x + 2 * y) % 7 != 0 for x in range(9)] for y in range(11)],
        (3, 4), wall_overrides=((4, 5),), victory=Victory.LEAST,
    )
    sandbox = ["." * 64 for _ in range(64)]
    sandbox[30] = "." * 60 + "BW.."
    sandbox[31] = "." * 60 + "WB.."
    boards = (
        ("corner 7x9", initial_position(Mode.CORNER_WALLS, 7, 9)),
        ("least 8x8", initial_position(Mode.LEAST)),
        ("river 64x32", initial_position(Mode.RIVER64)),
        ("sandbox 64x64", parse_legacy_board("\n".join(sandbox), victory=Victory.LEAST)),
        ("dungeon 9x11", dungeon),
    )
    times = [
        measure(label, seeded_prefix(position, args.seed, 6).with_turn(side), DifficultyId.NORMAL)
        for label, position in boards for side in (Cell.BLACK, Cell.WHITE)
    ]
    print(f"Extended-board Normal median={median(times):.1f} ms, max={max(times):.1f} ms", flush=True)


if __name__ == "__main__":
    main()
