"""Screen a D0 pattern asset against fixed-depth EX and independent reserve margins."""

import argparse
from collections import defaultdict
from dataclasses import asdict, dataclass, replace
import json
from math import isfinite
from pathlib import Path
from runpy import run_path
from time import monotonic
from unittest.mock import patch

from reversi_ex.ai import search
from reversi_ex.ai.bitboard import bit_indices
from reversi_ex.ai.evaluation import Evaluation, V4_FEATURE_NAMES
from reversi_ex.ai.pattern_v6 import WEIGHT_SCALE, PatternModel, feature_values
from reversi_ex.ai.profiles import resolve_profile
from reversi_ex.ai.result import CandidateRange
from reversi_ex.domain import Cell, Position, apply_move, resolve_turn


@dataclass(slots=True)
class Summary:
    completed: int = 0
    interrupted: int = 0
    regret: int = 0
    optimal: int = 0
    missed_wins: int = 0
    elapsed_ms: float = 0.0


def emit(record: dict) -> None:
    print(json.dumps(record), flush=True)


def local_evaluation(model: PatternModel, root: Position) -> type[Evaluation]:
    class LocalEvaluation(Evaluation):
        @property
        def asset_id(self) -> str:
            return model.asset_id

        def score(self, side, own_moves, other_moves):
            stones = bytearray(len(root.stones))
            for color in (Cell.BLACK, Cell.WHITE):
                for index in bit_indices(self.board.discs(color)[0]):
                    stones[index] = color
            leaf = Position(root.topology, bytes(stones), side, root.victory)
            return round(4096 * model.predict(leaf))

    return LocalEvaluation


def leaf_diagnostic(root: Position, pv, model: PatternModel) -> dict:
    leaf = root
    for move in pv:
        leaf = apply_move(resolve_turn(leaf).position, move)[0]
    resolution = resolve_turn(leaf)
    if resolution.result is not None:
        return {"terminal": True}
    leaf = resolution.position
    weights = model.weights[root.victory]
    values = feature_values(leaf)
    # Convert all contributions to the perspective of the mover at the root.
    sign = 1 if leaf.side_to_move == resolve_turn(root).position.side_to_move else -1
    shared = weights.keys() & values.keys()
    terms = {k: sign * values[k] * weights[k] / WEIGHT_SCALE for k in shared}
    global_terms = {V4_FEATURE_NAMES[root.victory][-k - 1]: round(value, 7)
                    for k, value in terms.items() if k < 0}
    local_sum = sum(value for k, value in terms.items() if k >= 0)
    return {"terminal": False, "turn": leaf.side_to_move.name, "global_terms": global_terms,
            "local_sum": local_sum, "global_sum": sum(v for k, v in terms.items() if k < 0),
            "unclipped": sum(terms.values()), "local_hits": sum(k >= 0 for k in shared),
            "local_nonzero": sum(k >= 0 for k in values)}


def diagnostic(root, profile, model, estimates, depth, oracle, fmt, deadline):
    """Full-width values and minimizing replies at each requested root depth."""
    rows = {move: {"move": fmt(move), "exact_utility": utility,
                   "loss": max(oracle.values()) - utility, "estimates": {}}
            for move, utility in oracle.items()}
    for name, evaluator, version in estimates:
        for horizon in sorted({1, depth}):
            with patch.object(search, "Evaluation", evaluator):
                result = search.search_ex(root, profile, candidate_range=CandidateRange.ALL_CANDIDATES,
                                          fixed_depth=horizon, evaluation_version=version, deadline=deadline)
            if result.source != "search" or result.status != "complete":
                raise TimeoutError(f"Incomplete diagnostic for {name} at depth {horizon}")
            if {c.move for c in result.candidates} != rows.keys():
                raise ValueError("Diagnostic omitted legal candidates.")
            for order, candidate in enumerate(result.candidates):
                record = {"score": candidate.score, "perspective": result.perspective.name,
                          "scale": candidate.value_kind,
                          "bound": candidate.bound, "complete": candidate.completeness,
                          "ordered_index": order, "pv": [fmt(move) for move in candidate.pv]}
                if name == "pattern-d0":
                    record["leaf"] = leaf_diagnostic(root, candidate.pv, model)
                rows[candidate.move]["estimates"].setdefault(name, {})[horizon] = record
    return list(rows.values())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("asset", type=Path)
    parser.add_argument("--split", choices=("tuning", "holdout", "reserve"), default="reserve")
    parser.add_argument("--depth", type=int, default=2, choices=range(1, 6))
    parser.add_argument("--position-ms", type=int, default=5000)
    parser.add_argument("--seconds", type=float, default=120)
    parser.add_argument("--diagnostics", action="store_true", help="Emit all candidate values, PVs and D0 terms.")
    args = parser.parse_args()
    if args.position_ms <= 0 or not isfinite(args.seconds) or args.seconds <= 0:
        parser.error("Specify positive position and evaluation limits.")

    runner = run_path(str(Path(__file__).with_name("benchmark-exai.py")))
    model = PatternModel.load(args.asset)
    profile = replace(resolve_profile("ex", "very_hard"), engine_version="ex-v3", budget_ms=args.position_ms)
    totals = defaultdict(Summary)
    if args.diagnostics:
        metadata = json.loads(args.asset.read_bytes())
        emit({"teacher_distribution": {k: metadata.get(k) for k in (
            "counts", "teachers", "game_statuses", "depth_counts", "family_counts", "phase_counts",
        )}})
    deadline = monotonic() + args.seconds
    considered = 0
    for record, root in runner["load_cases"](args.split, (), ()):
        if record["stage"] != "late":
            continue
        if monotonic() >= deadline:
            break
        oracle = runner["reference_utilities"](root)
        if not oracle:
            continue
        attainable = max(oracle.values())
        considered += 1
        estimates = (
            ("v3", Evaluation, 3), ("v4", Evaluation, 4), ("v5", Evaluation, 5),
            ("pattern-d0", local_evaluation(model, root), 3),
        )
        if args.diagnostics:
            emit({"case": record["id"], "rows": record["rows"], "turn": record["turn"],
                  "victory": record["victory"], "best_moves": [runner["notation"](move) for move, utility
                                                               in oracle.items() if utility == attainable],
                  "candidates": diagnostic(root, profile, model, estimates, args.depth, oracle,
                                           runner["notation"], deadline)})
        for name, evaluator, version in estimates:
            started = monotonic()
            with patch.object(search, "Evaluation", evaluator):
                result = search.search_ex(
                    root, profile, candidate_range=CandidateRange.BEST_MOVE, fixed_depth=args.depth,
                    evaluation_version=version, deadline=deadline,
                )
            elapsed = round((monotonic() - started) * 1000, 3)
            utility = oracle[result.candidates[0].move] if result.candidates else None
            total = totals[(name, root.victory.value)]
            total.elapsed_ms += elapsed
            if utility is None or result.source == "fallback" or result.status == "timeout":
                total.interrupted += 1
            else:
                total.completed += 1
                total.regret += attainable - utility
                total.optimal += utility == attainable
                total.missed_wins += attainable > 0 >= utility
            emit({"case": record["id"], "rule": root.victory.value, "model": name, "utility": utility,
                  "best": attainable, "selected": runner["notation"](result.candidates[0].move) if result.candidates else None,
                  "status": result.status, "ms": elapsed})
    emit({"screen": args.split, "depth": args.depth, "asset_id": model.asset_id, "cases_examined": considered,
          "totals": {"-".join(key): asdict(value) for key, value in totals.items()}})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
