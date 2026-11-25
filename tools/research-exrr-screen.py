"""Search with the frozen tuning shortlist. Emit per-root decisions and paired games."""

import argparse
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
from random import Random
from runpy import run_path
from time import monotonic
from unittest.mock import patch

from reversi_ex.ai import search
from reversi_ex.ai.bitboard import bit_indices
from reversi_ex.ai.evaluation import Evaluation, V4_FEATURE_SCALE
from reversi_ex.ai.pattern_v6 import PatternState
from reversi_ex.ai.profiles import resolve_profile
from reversi_ex.ai.result import CandidateRange, EX_POINT_LIMIT
from reversi_ex.domain import Cell, Position, Victory, apply_move, resolve_turn
from reversi_ex.storage.legacy_board import parse_legacy_board
from reversi_ex.storage.json_files import read_json, write_json

train = run_path(str(Path(__file__).with_name("train-ex-pattern.py")))
cheap_features = run_path(str(Path(__file__).with_name("research-exrr-teacher.py")))["cheap_features"]
PROFILE = replace(resolve_profile("ex", "very_hard"), engine_version="ex-v3")


def candidate_type(info, root):
    selection = info["shortlist"]
    if selection in ("v3", "v4", "v5"):
        return Evaluation
    name, mix = selection.split("@")
    weights = {int(k): float(mix) * v for k, v in info["corrections"][name].items()}
    need_local = any(k >= 0 for k in weights)
    need_global = any(k < 0 for k in weights)

    class ResidualEvaluation(Evaluation):
        @property
        def asset_id(self):
            return info["asset_id"]

        def score(self, side, own_moves, other_moves):
            base = super().score(side, own_moves, other_moves)
            if name == "cheap":
                correction = sum(v * weights[i] for i, v in enumerate(cheap_features(self, side, own_moves, other_moves)))
                return max(-EX_POINT_LIMIT, min(EX_POINT_LIMIT, round(base + correction)))
            correction = 0.0
            if need_global:
                # Match candidate training: recompute the v4 feature context at the leaf.
                ev = Evaluation(self.board, self.victory, 4, own_moves, other_moves)
                vec = ev.feature_vector(side, own_moves, other_moves)
                correction += sum(v * weights.get(-i - 1, 0) for i, v in enumerate(vec)) / V4_FEATURE_SCALE
            if need_local:
                stones = bytearray(len(root.stones))
                for color in (Cell.BLACK, Cell.WHITE):
                    for index in bit_indices(self.board.discs(color)[0]):
                        stones[index] = color
                leaf = Position(root.topology, bytes(stones), side, root.victory)
                correction += sum(v * weights.get(k, 0) for k, v in PatternState(leaf).features(side).items())
            return max(-EX_POINT_LIMIT, min(EX_POINT_LIMIT, round(base + correction)))

    return ResidualEvaluation


def turn(root, info, model, budget, depth, native_reference=False):
    start = monotonic()
    cls = Evaluation if model == "v3" else candidate_type(info, root)
    version = int(info["shortlist"][-1]) if model != "v3" and info["shortlist"] in ("v4", "v5") else 3
    metrics = search.SearchMetrics()
    native = model == "v3" and native_reference
    profile = resolve_profile("ex", "very_hard") if native else PROFILE
    with patch.object(search, "Evaluation", cls):
        search_start = monotonic()
        result = search.search_ex(
            root, replace(profile, budget_ms=budget), deadline=start + budget / 1000,
            fixed_depth=depth, evaluation_version=None if native else version,
            candidate_range=CandidateRange.BEST_MOVE, metrics=metrics,
        )
        search_end = monotonic()
    return result, {"search_call_ms": (search_end - search_start) * 1000, "preprocess_ms": metrics.preprocess_ms,
                    "engine_version": profile.engine_version, "asset_id": result.asset_id,
                    "evaluator": (info["shortlist"] if model != "v3" else "v6" if native else "v3"),
                    "last_completed_ms": metrics.completed_ms, "total_ms": (monotonic() - start) * 1000}


def positions(data, fixtures):
    bench = run_path(str(Path(__file__).with_name("benchmark-exai.py")))
    if fixtures:
        for item, root in bench["load_cases"]("reserve", (), ()):
            if item["stage"] == "late":
                yield item["id"], root, bench["reference_utilities"](root), "exact"
    else:
        for row in data["games"]:
            if row["split"] != "tune" or row["status"] != "complete":
                continue
            root = parse_legacy_board("\n".join(row["root"]), side_to_move=Cell[row["turn"]],
                                      victory=Victory(row["rule"]))
            yield row["seed"], root, {tuple(c["move"]): c["teacher_score"] for c in row["candidates"]}, row["scale"]


def screens(args, data, info, done):
    for case, root, scores, scale in positions(data, args.reserve):
        if args.rule and root.victory != args.rule:
            continue
        for name in ("v3", "residual"):
            key = f"root:{case}:{name}"
            if key in done:
                continue
            result, times = turn(root, info[root.victory], name, args.budget_ms, args.depth, args.native_reference)
            move = result.candidates[0].move if result.candidates else None
            yield {"id": key, "case": case, "rule": root.victory.value, "teacher": scale, "model": name,
                   "move": move, "loss": max(scores.values()) - scores[move] if move in scores else None,
                   "missed_win": max(scores.values()) > 0 >= scores[move] if move in scores and
                                    scale in ("exact", "rule-disc-margin") else None,
                   "status": result.status, "source": result.source, "backend": result.backend, "depth": result.depth, **times}


def paired_games(args, info, done):
    # Stage B pilot: fixed, independent openings, one swap per game seed.
    for family in ("small", "standard", "irregular"):
        for rule in Victory:
            if args.rule and rule != args.rule:
                continue
            seed = int.from_bytes(sha256(f"exrr-pilot-{args.opening_set}|{family}|{rule}".encode()).digest()[:8], "big")
            rng = Random(seed)
            root = train["start_position"](family, rule, rng, seed, monotonic() + 5)
            for _ in range(5):
                root = resolve_turn(root).position
                root = apply_move(root, rng.choice(train["legal_moves"](root)).coordinate)[0]
            for color in (Cell.BLACK, Cell.WHITE):
                game_id = f"game:{seed}:{color.name}"
                if game_id in done:
                    continue
                board, stats, total, search_time, overruns = root, {}, {}, {}, {}
                evaluators = {}
                while (resolution := resolve_turn(board)).result is None:
                    board = resolution.position
                    model = "residual" if board.side_to_move is color else "v3"
                    result, times = turn(board, info[rule], model, args.budget_ms, None, args.native_reference)
                    key = f"{model}:{result.status}:{result.source}:{result.backend}"
                    stats[key] = stats.get(key, 0) + 1
                    evaluators[model] = {"evaluator": times["evaluator"], "asset_id": times["asset_id"],
                                         "engine_version": times["engine_version"]}
                    total[model] = total.get(model, 0) + times["total_ms"]
                    search_time[model] = search_time.get(model, 0) + times["search_call_ms"]
                    overruns[model] = max(overruns.get(model, 0), times["total_ms"] - args.budget_ms)
                    if not result.candidates:
                        break
                    board = apply_move(board, result.candidates[0].move)[0]
                outcome = resolve_turn(board).result
                yield {"id": game_id, "seed": seed, "family": family, "rule": rule, "candidate_color": color.name,
                       "completed": outcome is not None, "score": (None if outcome is None else
                       0.5 if outcome.winner is None else int(outcome.winner is color)),
                       "turns": stats, "evaluators": evaluators, "total_ms": total, "search_call_ms": search_time,
                       "max_overrun_ms": overruns, "black_minus_white": board.stones.count(Cell.BLACK)
                       - board.stones.count(Cell.WHITE)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fit", type=Path, required=True)
    parser.add_argument("--candidates", type=Path, help="Generated candidate checkpoint for the tuning screen.")
    parser.add_argument("--reserve", action="store_true")
    parser.add_argument("--games", action="store_true")
    family = parser.add_mutually_exclusive_group()
    family.add_argument("--cheap", action="store_true")
    family.add_argument("--motif", action="store_true")
    family.add_argument("--builtin", choices=("v4", "v5"))
    parser.add_argument("--rule", choices=tuple(Victory))
    parser.add_argument("--budget-ms", type=int, default=400)
    parser.add_argument("--depth", type=int)
    parser.add_argument("--checkpoint", type=Path)
    parser.add_argument("--opening-set", type=int, default=1)
    parser.add_argument("--native-reference", type=Path, help="Use the pinned v6 DLL as the baseline.")
    args = parser.parse_args()
    if args.budget_ms <= 0:
        parser.error("Budget must be positive.")
    if args.native_reference:
        os.environ["REVERSI_EX_NATIVE_CORE"] = str(args.native_reference.resolve())
    if not args.candidates and not (args.games or args.reserve):
        parser.error("The tuning screen requires --candidates.")
    data = read_json(args.candidates) if args.candidates else None
    info = json.loads(args.fit.read_text())["rules"]
    if args.cheap or args.motif or args.builtin:
        for head in info.values():
            head["shortlist"] = args.builtin or head["cheap_shortlist" if args.cheap else "motif_shortlist"]
    digest = sha256(args.fit.read_bytes()).hexdigest()
    for rule, head in info.items():
        head["asset_id"] = f"sha256:{digest}/{rule}/{head['shortlist']}"
    plan = {"fit_sha256": digest,
            "candidate_sha256": sha256(args.candidates.read_bytes()).hexdigest() if args.candidates else None,
            "budget_ms": args.budget_ms, "depth": args.depth, "games": args.games,
            "reserve": args.reserve, "cheap": args.cheap, "motif": args.motif, "builtin": args.builtin,
            "rule": args.rule, "opening_set": args.opening_set, "recipe": 1,
            "reference_core": sha256(args.native_reference.read_bytes()).hexdigest() if args.native_reference else None}
    checkpoint = read_json(args.checkpoint) if args.checkpoint and args.checkpoint.exists() else {
        "plan": plan, "rows": [],
    }
    if checkpoint["plan"] != plan:
        raise ValueError("Different comparison settings in checkpoint.")
    done = {r["id"] for r in checkpoint["rows"]}
    for row in (paired_games(args, info, done) if args.games else screens(args, data, info, done)):
        checkpoint["rows"].append(row)
        if args.checkpoint:
            write_json(args.checkpoint, checkpoint)
        print(json.dumps(row), flush=True)


if __name__ == "__main__":
    main()
