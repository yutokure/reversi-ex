"""Check shallow-to-deep ProbCut errors on signed root-mover utilities of tuning candidates."""

import argparse
from collections import defaultdict
import json
from math import ceil
from pathlib import Path
from time import monotonic

from reversi_ex.ai.ex_core import NativeExCore
from reversi_ex.domain import Cell, Victory
from reversi_ex.storage.legacy_board import parse_legacy_board


def sample(core, position, depth):
    frames = []
    status = core.search_midgame(position, deadline=monotonic() + 2, depth_limit=depth, all_candidates=True,
                                fixed=True, on_snapshot=lambda _, snapshot: frames.append(snapshot))
    if status != "complete" or not frames or frames[-1].depth != depth:
        return None
    return {line.move: line.utility for line in frames[-1].candidates}


def quantile(values, fraction):
    return sorted(values)[ceil(len(values) * fraction) - 1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("library", type=Path)
    args = parser.parse_args()
    core = NativeExCore(args.library.resolve())
    data = json.loads((Path(__file__).resolve().parents[1] / "tests/fixtures/exai/tuning.json").read_text())
    fits = defaultdict(list)
    comparisons = []
    for row in data:
        if "fixed_depth" not in row or len(row["rows"]) * len(row["rows"][0]) > 128:
            continue
        position = parse_legacy_board("\n".join(row["rows"]), side_to_move=Cell[row["turn"].upper()],
                                      victory=Victory(row["victory"]))
        shallow = sample(core, position, 2)
        deep = sample(core, position, 4)
        if not shallow or not deep or shallow.keys() != deep.keys():
            print(json.dumps(dict(case=row["id"], skipped="incomplete depth")))
            continue
        # Terminal bonuses and heuristic EX points have different scales.
        if any(abs(value) >= 8192 for scores in (shallow, deep) for value in scores.values()):
            print(json.dumps(dict(case=row["id"], skipped="terminal utility")))
            continue
        errors = [deep[m] - shallow[m] for m in deep]
        key = row["victory"]
        phase = 1 - (position.stones.count(0) - sum(position.topology.wall_mask)) / (
            len(position.stones) - sum(position.topology.wall_mask))
        if row["id"].endswith("-1"):
            fits[key].extend(errors)
        else:
            comparisons.append((row, shallow, deep))
        print(json.dumps(dict(case=row["id"], phase=round(phase, 3), samples=len(errors),
                              minimum=min(errors), maximum=max(errors), p50=quantile(errors, .5),
                              p95=quantile(errors, .95))))
    for row, shallow, deep in comparisons:
        errors = fits[row["victory"]]
        if not errors:
            continue
        margin = quantile(errors, .95)
        alpha = -16384
        cuts = missed = 0
        # Simulate beta cutoffs after the TT-independent shallow ordering.
        # Accepted probes establish the incumbent using the complete deep value.
        for move in sorted(shallow, key=lambda m: (-shallow[m], m)):
            if shallow[move] + margin <= alpha:
                cuts += 1
                missed += deep[move] > alpha
            else:
                alpha = max(alpha, deep[move])
        print(json.dumps(dict(case=row["id"], training_candidates=len(errors), margin=margin,
                              cuts=cuts, unsound=missed, root_loss=max(deep.values()) - alpha)))


if __name__ == "__main__":
    main()
