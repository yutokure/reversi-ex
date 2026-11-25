"""Compare product endgame proofs with the domain minimax and a pinned v6 library."""

import argparse
from dataclasses import replace
import json
from pathlib import Path
from random import Random
import runpy
from statistics import median
from time import monotonic
from unittest.mock import patch

from reversi_ex.ai.ex_core import NativeExCore
from reversi_ex.ai.profiles import resolve_profile
from reversi_ex.ai.result import CandidateRange
from reversi_ex.ai.search import SearchMetrics, search_ex
from reversi_ex.domain import Cell, Mode, Victory, apply_move, initial_position, legal_moves, resolve_turn

BENCH = runpy.run_path(str(Path(__file__).with_name("benchmark-exai.py")))


def measure(position, scoring, scope, core):
    metrics = SearchMetrics()
    with patch("reversi_ex.ai.native_search.available_core", return_value=core):
        start = monotonic()
        result = search_ex(position, resolve_profile("ex", "very_hard"), scoring_id=scoring,
                           candidate_range=scope, metrics=metrics)
        elapsed = (monotonic() - start) * 1000
    return result, {"total_ms": elapsed, "completed_ms": metrics.completed_ms, "nodes": metrics.nodes,
                    "backend": result.backend, "status": result.status, "termination_reason": result.termination_reason}


def check(case, pos, truth, scoring, scope, result):
    sign = -1 if resolve_turn(pos).passed else 1
    rule = -1 if pos.victory is Victory.LEAST else 1
    expected = {move: sign * (rule * v if scoring == "actual_discs" else (v > 0) - (v < 0))
                for move, v in truth.items()}
    best = max(truth.values())
    if (result.status != "complete" or result.completeness != "exact" or result.scoring_id != scoring
            or result.score != expected[result.candidates[0].move]
            or truth[result.candidates[0].move] != best and scoring == "actual_discs"
            or scoring == "wdl" and result.score != sign * ((best > 0) - (best < 0))
            or result.legal_count != len(truth) or result.candidate_range != scope
            or len(result.candidates) != (len(truth) if scope is CandidateRange.ALL_CANDIDATES else 1)
            or any(c.score != expected[c.move] or c.bound != "exact" or c.completeness != "exact"
                   for c in result.candidates)):
        raise ValueError(f"{case} {scoring} {scope}: {result}")


def solver_series(cores):
    # Independent games within a seed/terrain, with nested snapshots at each
    # remaining depth; these are correlated throughput probes.
    for mode in (Mode.NORMAL, Mode.CORNER_WALLS):
        for seed in (2026112560, 2026112561):
            random = Random(seed)
            position = initial_position(mode, 8, 8)
            while True:
                turn = resolve_turn(position)
                if turn.result is not None:
                    break
                remaining = position.stones.count(Cell.EMPTY) - position.topology.wall_mask.count(1)
                if remaining in (8, 10, 12, 14):
                    for rule in Victory:
                        board = replace(position, victory=rule)
                        for scoring in ("actual_discs", "wdl"):
                            expected = None
                            for name, core in cores.items():
                                start = monotonic()
                                result = core.solve_exact(board, scoring=scoring, budget_ms=1500)
                                elapsed = (monotonic() - start) * 1000
                                if result.status == "complete":
                                    if expected is not None and expected != result.score:
                                        raise ValueError(f"Proof disagreement on {board.position_hash}")
                                    expected = result.score
                                print(json.dumps({"build": name, "mode": mode.value, "seed": seed,
                                                  "remaining": remaining, "rule": rule.value, "scoring": scoring,
                                                  "position": board.position_hash, "status": result.status,
                                                  "total_ms": elapsed, "nodes": result.nodes,
                                                  "score": result.score}), flush=True)
                if remaining <= 8:
                    break
                move = random.choice(legal_moves(turn.position))
                position = apply_move(turn.position, move.coordinate)[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--split", choices=("holdout", "reserve"), default="holdout")
    parser.add_argument("--solver-series", action="store_true",
                        help="Run 8/10/12/14-empty dedicated-solver probes using two seeded games per terrain")
    options = parser.parse_args()
    cores = {name: NativeExCore(getattr(options, name)) for name in ("baseline", "candidate")}
    if options.solver_series:
        solver_series(cores)
        return
    cases = json.loads((BENCH["FIXTURES"] / (options.split + ".json")).read_text())
    elapsed = {}
    for case in cases:
        if case["stage"] != "late":
            continue
        pos = BENCH["load_case"](case)
        truth = BENCH["reference_utilities"](pos)
        for scoring in ("actual_discs", "wdl"):
            for scope in CandidateRange:
                # The older library's explicit WDL path uses Python. Monitor
                # these independently from margin timing, both at the same limit.
                for name, core in cores.items():
                    result, row = measure(pos, scoring, scope, core)
                    print(json.dumps({"case": case["id"], "scoring": scoring, "scope": scope,
                                      "build": name, **row}), flush=True)
                    if name == "candidate" or result.status == "complete":
                        check(case["id"], pos, truth, scoring, scope, result)
                    elapsed.setdefault((name, scoring, scope), []).append(row["total_ms"])
    for key, times in elapsed.items():
        print(json.dumps({"build": key[0], "scoring": key[1], "scope": key[2],
                          "n": len(times), "median_ms": median(times)}))


if __name__ == "__main__":
    main()
