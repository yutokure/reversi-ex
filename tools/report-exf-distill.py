"""Summarize a frozen EXF02 screen, retaining missing requests and incomplete games."""

import argparse
from collections import Counter, defaultdict
from hashlib import sha256
from math import ceil, comb, log, sqrt
import json
from pathlib import Path
from statistics import mean, median

from reversi_ex.storage.json_files import write_json


def load(path, action, asset):
    with path.open() as stream:
        plan = json.loads(next(stream))
        rows = [json.loads(line) for line in stream]
    if plan["action"] != action or plan["fit"] != asset:
        raise ValueError(f"Different model or action in {path}")
    if len({r["id"] for r in rows}) != len(rows):
        raise ValueError(f"Duplicate completed record in {path}")
    return plan, rows


def roots(rows):
    result = {}
    groups = defaultdict(list)
    for r in rows:
        groups[(r["kind"], r["budget"], r["rule"], r["quality"], r["model"])].append(r)
    for (kind, budget, rule, quality, model), group in sorted(groups.items()):
        usable = [r for r in group if r["loss"] is not None]
        elapsed = sorted(r["ms"] for r in group)
        native = [r["native_ms"] for r in group if "native_ms" in r]
        result[f"{kind}-{budget}/{rule}/{quality}/{model}"] = {
            "requests": len(group),
            "uncomputed": len(group) - len(usable),
            "loss": sum(r["loss"] for r in usable),
            "optimal": sum(r["loss"] == 0 for r in usable),
            "exact_missed": sum(r["missed"] is True for r in usable)
            if quality == "A"
            else None,
            "scaled_with_uncomputed_as_one": mean(
                r["scaled"] if r["loss"] is not None else 1.0 for r in group
            ),
            "proved": sum(r["proved"] for r in group),
            "status": Counter(r["status"] for r in group),
            "fallback": sum(r["fallback"] for r in group),
            "response_ms_mean": mean(elapsed),
            "response_ms_p50": median(elapsed),
            "response_ms_p95": elapsed[ceil(0.95 * len(elapsed)) - 1],
            "cpu_ms_mean": mean(r["cpu_ms"] for r in group),
            "native_ms_mean": mean(native) if native else None,
            "response_over_budget": sum(t > budget for t in elapsed)
            if kind == "time"
            else None,
        }
    return result


def verify_replays(rows, mode):
    from runpy import run_path
    from reversi_ex.ai.bitboard import BitBoard
    from reversi_ex.domain import Cell, opponent

    saved = [r for r in rows if "moves" in r and r["status"] == "complete"]
    if not saved:
        return
    harness = run_path(str(Path(__file__).with_name("screen-exf-distill.py")))
    starts = {}
    for budget, family, rule, series, name in harness["game_plan"](mode):
        _, root = harness["game_start"](
            family, rule, name, 12 if mode in ("veryhard-games", "master-games") else 8
        )
        starts[budget, family, rule, series] = root
    for row in saved:
        root = starts[row["budget"], row["family"], row["rule"], row.get("series")]
        board, side = BitBoard(root), root.side_to_move
        if root.position_hash != row["start"]:
            raise ValueError("Opening differs from recorded game")
        for move in row["moves"]:
            if not board.legal(side):
                side = opponent(side)
            bit = 1 << root.topology.index_at(tuple(move))
            flips = board.flips(side, bit)
            if not flips:
                raise ValueError("Illegal replay move")
            board.make(side, bit, flips)
            side = opponent(side)
        if (
            board.legal(Cell.BLACK)
            or board.legal(Cell.WHITE)
            or (board.black.bit_count(), board.white.bit_count())
            != (row["final_black"], row["final_white"])
        ):
            raise ValueError(
                "Independent bitboard replay fails final count or terminality"
            )


def games(rows, mode):
    verify_replays(rows, mode)
    grouped = defaultdict(dict)
    for r in rows:
        if mode in ("veryhard-games", "master-games"):
            profile, limit = (
                ("very_hard", 2400) if mode == "veryhard-games" else ("master", 6000)
            )
            if (r["difficulty"], r["budget"]) != (profile, limit) or len(
                r["affinity"]
            ) != 1:
                raise ValueError(
                    "Different product difficulty, time, or CPU allocation"
                )
        if r["status"] == "complete" and "final_black" in r:
            margin = r["final_black"] - r["final_white"]
            margin *= -1 if r["rule"] == "least" else 1
            margin *= 1 if r["color"] == "BLACK" else -1
            score = 0.5 if margin == 0 else int(margin > 0)
            if (
                score != r["score"]
                or len(r["moves"])
                != r["counts"]["moves/base"] + r["counts"]["moves/fit"]
            ):
                raise ValueError(
                    "Recorded WDL or placement count conflicts with the scored game"
                )
        grouped[r["rule"], r["budget"]][r["family"], r.get("series"), r["color"]] = r
    result = {}
    layouts = {
        "games": (
            [(r, b) for r in ("most", "least") for b in (100, 400)],
            ("standard", "irregular"),
            (None,),
        ),
        "confirm": ([("least", 400)], ("standard", "irregular"), range(4)),
        "growth": ([("least", 400)], ("standard", "irregular"), range(2)),
        "control-games": ([("least", 400)], ("standard", "irregular"), range(2)),
        "veryhard-games": ([("least", 2400)], ("standard",), range(2)),
        "master-games": ([("least", 6000)], ("standard",), range(2)),
    }
    conditions, families, series = layouts[mode]
    for rule, budget in conditions:
        group = grouped[rule, budget]
        pairs = {}
        lo, hi = [], []
        for family in families:
            for i in series:
                pair = [group.get((family, i, color)) for color in ("BLACK", "WHITE")]
                if all(pair) and (
                    pair[0]["start"] != pair[1]["start"]
                    or pair[0]["seed"] != pair[1]["seed"]
                ):
                    raise ValueError("Colors do not share a common opening")
                scores = [
                    group.get((family, i, color), {}).get("score")
                    for color in ("BLACK", "WHITE")
                ]
                pairs[family if i is None else f"{family}-{i}"] = scores
                lo.append(sum(0 if x is None else x for x in scores) / 2)
                hi.append(sum(1 if x is None else x for x in scores) / 2)
        counts, times = Counter(), Counter()
        for r in group.values():
            counts.update(r["counts"])
            times.update(r["ms"])
        # The two colors of each opening form one sample. Budgets are not pooled.
        radius = sqrt(log(40) / (2 * len(pairs)))
        positive = sum(x > 0.5 for x in lo)
        nonzero = sum(x != 0.5 for x in lo)
        p = sum(comb(nonzero, k) for k in range(positive, nonzero + 1)) / 2**nonzero
        unplayed = sum(x is None for g in pairs.values() for x in g)
        result[f"{rule}/{budget}"] = {
            "independent_openings": len(pairs),
            "games_with_verified_replay": sum(
                "moves" in r and r["status"] == "complete" for r in group.values()
            ),
            "scores_black_white": pairs,
            "unplayed_or_incomplete": unplayed,
            "worst_best_missing": [mean(lo), mean(hi)],
            "paired_hoeffding_95": [
                max(0, mean(lo) - radius),
                min(1, mean(hi) + radius),
            ],
            "one_sided_pair_sign_p": p if not unplayed else None,
            "counts": counts,
            "time_totals_ms": times,
        }
    return result


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in (
        "asset",
        "screen",
        "product",
        "games",
        "confirm",
        "growth",
        "veryhard-games",
        "master-games",
        "control-games",
        "ablation",
        "parity",
        "cost",
        "output",
    ):
        p.add_argument("--" + name, type=Path, required=True)
    args = p.parse_args()
    asset = sha256(args.asset.read_bytes()).hexdigest()
    result = {
        "asset_id": json.loads(args.asset.read_bytes())["asset_id"],
        "selection_file_sha256": asset,
    }
    plans = {}
    for mode in (
        "screen",
        "product",
        "games",
        "confirm",
        "growth",
        "veryhard-games",
        "master-games",
        "control-games",
        "ablation",
        "parity",
        "cost",
    ):
        plan, records = load(getattr(args, mode.replace("-", "_")), mode, asset)
        plans[mode] = plan
        if mode in ("screen", "product", "ablation"):
            result[mode] = roots(records)
            if mode == "screen":
                terrain = defaultdict(list)
                for row in records:
                    if row["kind"] == "time" and row["budget"] == 400:
                        terrain[row["family"]].append(row)
                result["terrain_400ms"] = {
                    family: roots(samples) for family, samples in terrain.items()
                }
        elif mode == "control-games":
            result[mode] = games(
                [
                    r
                    for r in records
                    if r["id"] not in ("control-check", "control-cost")
                ],
                mode,
            )
            result["control_diagnostics"] = [
                r for r in records if r["id"] in ("control-check", "control-cost")
            ]
            result["control_library_sha256"] = plan["builds"]["library"]
        elif mode in ("games", "confirm", "growth", "veryhard-games", "master-games"):
            result[mode] = games(records, mode)
        else:
            if len(records) != 1:
                raise ValueError(f"Incomplete {mode} check")
            result[mode] = records[0]
    for name, plan in plans.items():
        expected = plans["screen"]["builds"]
        if (
            plan["data"] != plans["screen"]["data"]
            or plan["builds"]["base"] != expected["base"]
        ):
            raise ValueError("Reports use different baselines or datasets")
        if (
            plan.get("frozen_study_sha256")
            if name == "control-games"
            else plan["builds"]["library"]
        ) != expected["library"]:
            raise ValueError("Unexpected research library")
    result["growth_reference_asset_sha256"] = plans["growth"]["reference_asset"]
    result["growth_reference"] = plans["growth"]["reference_description"]
    result["builds"] = plans["screen"]["builds"]
    result["data_sha256"] = plans["screen"]["data"]
    write_json(args.output, result)
