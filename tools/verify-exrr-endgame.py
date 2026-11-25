"""Check both native proof scopes on independently generated small boards."""

import argparse
from collections import Counter
import json
from pathlib import Path
from random import Random
import runpy

from reversi_ex.ai.ex_core import NativeExCore
from reversi_ex.ai.result import CandidateRange
from reversi_ex.domain import Cell, Position, Victory, apply_move, resolve_turn
from reversi_ex.domain.board import opponent

endgame = runpy.run_path(str(Path(__file__).with_name("benchmark-exrr-endgame.py")))
reference_utilities = endgame["BENCH"]["reference_utilities"]


def positions(seed, count):
    rng = Random(seed)
    for index in range(count):
        width, height = rng.choice(((4, 4), (5, 4), (5, 5), (8, 4)))
        side = rng.choice((Cell.BLACK, Cell.WHITE))
        size = width * height
        floor = rng.sample(range(size), rng.randint(size // 2, size))
        empty = set(rng.sample(floor, rng.randint(3, min(7, len(floor)))))
        cells = [Cell.WALL if i not in floor else Cell.EMPTY if i in empty else rng.choice((Cell.BLACK, Cell.WHITE))
                 for i in range(size)]
        if index % 4 == 0:
            width = height = 4
            cells = [rng.choice((Cell.WHITE, Cell.BLACK)) if i not in empty else Cell.EMPTY for i in range(16)]
        for rule in Victory:
            yield Position.from_rows([cells[i:i + width] for i in range(0, len(cells), width)],
                                     side_to_move=side, victory=rule)


def terminal_score(position, viewpoint, scoring):
    margin = position.stones.count(viewpoint) - position.stones.count(opponent(viewpoint))
    if scoring == "actual_discs":
        return margin
    utility = -margin if position.victory is Victory.LEAST else margin
    return (utility > 0) - (utility < 0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("library", type=Path)
    parser.add_argument("--seed", type=int, default=43312917)
    parser.add_argument("--boards", type=int, default=256)
    args = parser.parse_args()
    core = NativeExCore(args.library)
    if not core.has_endgame_controller or args.boards < 1:
        parser.error("Use an endgame-controller build and at least one board.")
    stats = Counter()
    for pos in positions(args.seed, args.boards):
        turn = resolve_turn(pos)
        truth = reference_utilities(pos)
        stats["positions"] += 1
        stats["passed"] += turn.passed is not None
        stats["terminal"] += not truth
        best = max(truth.values()) if truth else terminal_score(pos, pos.side_to_move, "wdl")
        stats["draw"] += best == 0
        stats["tied_best"] += sum(score == best for score in truth.values()) > 1
        for scoring in ("wdl", "actual_discs"):
            for scope in CandidateRange:
                result, _ = endgame["measure"](pos, scoring, scope, core)
                if (result.backend != f"ex-native-{core.variant}-v2" or result.passed != turn.passed
                        or result.bound != "exact" or result.selective or not result.pv_complete):
                    raise ValueError((pos, result))
                if truth:
                    endgame["check"](pos.position_hash, pos, truth, scoring, scope, result)
                elif (result.status != "complete" or result.score != terminal_score(pos, pos.side_to_move, scoring)
                      or result.completeness != "exact" or result.candidates or result.scoring_id != scoring
                      or result.legal_count != 0 or result.candidate_range != scope):
                    raise ValueError((pos, result))
                for candidate in result.candidates:
                    leaf = pos
                    for move in candidate.pv:
                        leaf = apply_move(resolve_turn(leaf).position, move)[0]
                    if (not candidate.pv_complete or not resolve_turn(leaf).result
                            or terminal_score(leaf, pos.side_to_move, scoring) != candidate.score):
                        raise ValueError((pos, candidate))
                    stats["candidate_pvs"] += 1
                stats["requests"] += 1
    print(json.dumps({"seed": args.seed, "boards": args.boards, **stats}))


if __name__ == "__main__":
    main()
