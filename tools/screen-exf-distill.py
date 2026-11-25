"""Re-search D1 tuning roots and play color-swapped games with frozen EX residuals."""

import argparse
from collections import Counter, defaultdict
from itertools import combinations
from math import isfinite
from ctypes import POINTER, Structure, c_double, c_int, c_int32
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import os
from random import Random
from runpy import run_path
from time import monotonic, process_time
from statistics import median, quantiles
from unittest.mock import patch

from reversi_ex.ai import native_search
from reversi_ex.ai.ex_core import NativeExCore
from reversi_ex.ai.profiles import resolve_profile
from reversi_ex.ai.result import CandidateRange
from reversi_ex.ai.search import SearchMetrics, search_ex
from reversi_ex.domain import (
    Cell,
    Victory,
    apply_move,
    legal_moves,
    resolve_turn,
)

study = run_path(str(Path(__file__).with_name("research-exf-distill.py")))
generate = run_path(str(Path(__file__).with_name("train-ex-pattern.py")))
PROFILE = resolve_profile("ex", "very_hard")


class Pair(Structure):
    _fields_ = [("key", c_int32), ("weight", c_int32)]


def compile_head(model):
    weights = {int(k): v for k, v in model["weights"].items()}
    if not weights.keys() <= set(study["KEYS"]) or not all(
        isfinite(v) and abs(v) <= 8192 for v in weights.values()
    ):
        raise ValueError("Invalid research asset coefficient")
    global_head = (c_double * 8)(*(weights.get(i, 0.0) for i in range(8)))
    lines = [(k, round(16 * v)) for k, v in weights.items() if k >= 8 and round(16 * v)]
    return global_head, (Pair * len(lines))(*(Pair(k, v) for k, v in sorted(lines)))


def query(
    core, model, root, kind, budget, all_moves=False, profile=PROFILE, stop_at=None
):
    start, cpu = monotonic(), process_time()
    if model is not None:
        if "output_mix" in model:
            fn = core._library.rex_exf_output_mix
            fn.argtypes = (c_int,)
            fn.restype = None
            fn(int(model["output_mix"]))
        packed = compile_head(model)
        fn = core._library.rex_exf_set_head
        fn.argtypes = (POINTER(c_double), POINTER(Pair), c_int)
        fn.restype = c_int
        if fn(packed[0], packed[1], len(packed[1])) != 1:
            raise ValueError("Unsupported research weights.")
    info = {}
    if kind in ("nodes", "depth"):
        opts = dict(
            seconds=max(0.001, (start + 2) - monotonic()),
            nodes=budget if kind == "nodes" else 0,
            depth=budget if kind == "depth" else 128,
            fixed=kind == "depth",
            all_moves=all_moves,
        )
        snap, timing = study["snapshot"](core, root, **opts)
        move = snap.candidates[0].move if snap and snap.candidates else None
        info.update(
            status=timing["status"],
            charged_nodes=(
                budget
                if kind == "nodes" and timing["status"] == "node_limit"
                else snap.nodes
                if snap and timing["status"] == "complete"
                else None
            ),
            depth=snap.depth if snap else None,
            nodes=snap.nodes if snap else 0,
            proved=bool(snap and snap.solved and not snap.selective),
            published_value=snap.utility if snap else None,
            value_scale="v3-internal-utility",
            backend=f"ex-native-{core.variant}-v2",
            fallback=False,
        )
        candidates = {c.move: c.utility for c in snap.candidates} if snap else {}
    else:
        metrics = SearchMetrics()
        native_ms = 0.0
        midgame = core.search_midgame

        def recorded_search(*args, **kwargs):
            nonlocal native_ms
            entered = monotonic()
            try:
                return midgame(*args, **kwargs)
            finally:
                native_ms += (monotonic() - entered) * 1000

        with (
            patch.object(native_search, "available_core", return_value=core),
            patch.object(core, "search_midgame", recorded_search),
        ):
            result = search_ex(
                root,
                replace(profile, budget_ms=budget),
                deadline=min(start + budget / 1000, stop_at)
                if stop_at is not None
                else start + budget / 1000,
                candidate_range=CandidateRange.BEST_MOVE,
                metrics=metrics,
            )
        move = result.candidates[0].move if result.candidates else None
        info.update(
            status=result.status,
            depth=result.depth,
            nodes=metrics.nodes,
            backend=result.backend,
            completed_ms=metrics.completed_ms,
            native_ms=native_ms,
            proved=result.completeness == "exact"
            and result.value_kind == "exact_disc_difference"
            and result.bound == "exact",
            published_value=result.score,
            adapter_asset_id=result.asset_id,
            value_scale=result.scoring_id,
            fallback=result.source == "fallback"
            or result.backend != "ex-native-generic-v2",
        )
        candidates = {}
    info.update(ms=(monotonic() - start) * 1000, cpu_ms=(process_time() - cpu) * 1000)
    return move, candidates, info


def data_digest(path, count):
    digest = sha256()
    with path.open("rb") as stream:
        for _ in range(count):
            line = stream.readline()
            if not line.endswith(b"\n"):
                raise ValueError("Teacher prefix incomplete")
            digest.update(line)
    return digest.hexdigest()


def selected(data, limit, per_stratum, *, target="check", skip=0, product=False):
    eligible = defaultdict(list)
    with data.open() as stream:
        for number, line in enumerate(stream, 1):
            if number > limit or not line.endswith("\n"):
                break
            row = json.loads(line)
            if (
                number <= skip
                or row["split"] != "tune"
                or study["partition"](row) != target
            ):
                continue
            if product and (
                row["family"] not in ("standard", "odd", "irregular")
                or row["stage"] not in ("early", "mid")
                or row["quality"] != "B"
            ):
                continue
            eligible[(row["rule"], row["family"], row["quality"])].append(row)
    return [
        row
        for group in sorted(eligible)
        for row in sorted(
            eligible[group],
            key=lambda r: sha256(("verify|" + r["game_id"]).encode()).hexdigest(),
        )[:per_stratum]
    ]


def parity(cores, heads, rows):
    counts = Counter()
    for row in rows:
        root = study["root_of"](row)
        _, ref, _ = query(cores["base"], None, root, "depth", 1, True)
        _, zero, _ = query(cores["new"], {"weights": {}}, root, "depth", 1, True)
        if not ref or ref != zero:
            raise ValueError(("lambda zero", row["index"]))
        counts["zero-root"] += 1
        board = study["BitBoard"](root)
        e = study["Evaluation"](
            board, root.victory, 3, board.legal(Cell.BLACK), board.legal(Cell.WHITE)
        )
        frontier = None
        if len(root.stones) <= 256 and len(ref) <= 24:
            frontier_module = run_path(
                str(Path(__file__).with_name("research-exf-minimax.py"))
            )
            frontier = frontier_module["frontier"](row, lines=True)
        _, ref2, _ = query(cores["base"], None, root, "depth", 2, True)
        _, zero2, _ = query(cores["new"], {"weights": {}}, root, "depth", 2, True)
        if ref2 != zero2 or not ref2:
            raise ValueError(("lambda zero, depth two", row["index"]))
        counts["zero-depth2-candidates"] += len(ref2)
        timed = []
        for core, packed in (
            (cores["base"], None),
            (cores["new"], heads[root.victory]["fit"]),
        ):
            _, _, cost = query(core, packed, root, "depth", 1, True)
            timed.append(cost)
        if (
            timed[0]["nodes"] != timed[1]["nodes"]
            or timed[0]["status"] != "complete"
            or timed[1]["status"] != "complete"
        ):
            raise ValueError("Full width depth-one node count differs.")
        counts["equal-nodes"] += timed[0]["nodes"]
        counts["equal-nodes-base-us"] += round(1000 * timed[0]["ms"])
        counts["equal-nodes-fit-us"] += round(1000 * timed[1]["ms"])
        for form, model in heads[root.victory].items():
            head = model
            _, candidates, _ = query(cores["new"], head, root, "depth", 1, True)
            if candidates.keys() != ref.keys():
                raise ValueError("Incomplete native parity result.")
            w = {
                int(k): float(v) if int(k) < 8 else round(16 * v) / 16
                for k, v in model["weights"].items()
            }
            if frontier is not None:
                import numpy as np

                vector = np.array([w.get(k, 0.0) for k in study["KEYS"]])
                x = frontier["x"]
                lens = np.array(frontier["lengths"])
                starts = np.cumsum(np.r_[0, lens[:-1]])
                sign = np.repeat(frontier["signs"], lens)
                values, _, _ = frontier_module["principal"](
                    x[:, 0], x[:, 1:], vector, starts, lens, sign
                )
                _, actual, _ = query(cores["new"], head, root, "depth", 2, True)
                for move, expected in zip(frontier["moves"], values, strict=True):
                    if abs(actual[move] - expected) > 1:
                        raise ValueError(
                            (
                                "minimax depth2",
                                row["index"],
                                move,
                                form,
                                actual[move],
                                expected,
                            )
                        )
                    counts[form + ":depth2-match"] += int(actual[move] == expected)
                    counts[form + ":depth2-total"] += 1
            for move, baseline in ref.items():
                x = study["make_features"](root, e, [move])
                if x is None:
                    expected = baseline
                else:
                    correction = sum(
                        w.get(k, 0) * float(x[i + 1])
                        for i, k in enumerate(study["KEYS"])
                    )
                    expected = round(float(x[0]) + max(-384, min(384, correction)))
                    expected = min(8191, max(-8191, expected))
                if abs(candidates[move] - expected) > 1:
                    raise ValueError(
                        (row["index"], move, form, candidates[move], expected)
                    )
                counts[form + ":match"] += int(candidates[move] == expected)
                counts[form + ":total"] += 1
    return dict(counts)


def costs(cores, heads, rows):
    groups = defaultdict(list)
    nodes = Counter()
    for row in rows:
        root = study["root_of"](row)
        measurements = defaultdict(list)
        for rep in range(17):
            order = ("base", "fit") if (rep + row["index"]) % 2 else ("fit", "base")
            sample = {}
            for model in order:
                head = None if model == "base" else heads[root.victory]["fit"]
                _, _, timing = query(
                    cores["base" if head is None else "new"],
                    head,
                    root,
                    "depth",
                    1,
                    True,
                )
                if timing["status"] != "complete":
                    raise ValueError("Incomplete fixed-node cost sample")
                sample[model] = timing["nodes"]
                if rep:
                    measurements[model].append(timing["ms"])
            if sample["base"] != sample["fit"]:
                raise ValueError("Different node counts in paired cost sample")
        rule = row["rule"]
        nodes[rule] += 16 * sample["base"]
        groups[rule].append(median(measurements["fit"]) / median(measurements["base"]))
    return {
        rule: {
            "roots": len(ratios),
            "nodes_per_build": nodes[rule],
            "median_ratio": median(ratios),
            "p95_ratio": quantiles(ratios, n=20, method="inclusive")[18],
        }
        for rule, ratios in groups.items()
    }


def native_selection(args, cores, frozen):
    """Choose one challenger per rule with actual full-width minimax in the selection partition."""
    assets = [frozen, json.loads(args.minimax.read_bytes())]
    candidates = {r: {} for r in frozen["rules"]}
    for asset in assets:
        for rule, item in asset["rules"].items():
            candidates[rule].update(item["models"])
    rows = selected(args.data, frozen["source_root_cap"], 10000, target="select")
    fit_sha = sha256(args.asset.read_bytes() + args.minimax.read_bytes()).hexdigest()
    journal = args.output.with_suffix(".jsonl")
    plan = {
        "id": "manifest",
        "fit": fit_sha,
        "data": data_digest(args.data, frozen["source_root_cap"]),
        "cap": frozen["source_root_cap"],
        "builds": {
            k: sha256(p.read_bytes()).hexdigest()
            for k, p in (("base", args.base), ("library", args.library))
        },
    }
    if journal.exists():
        recorded = read_records(journal)
        if recorded[0] != plan:
            raise ValueError("Selection checkpoint does not match its dependencies")
    else:
        emit(journal, plan)
        recorded = []
    done = {r["id"] for r in recorded}
    for row in rows:
        r = row["rule"]
        root = study["root_of"](row)
        teacher = {tuple(c["move"]): c["teacher_score"] for c in row["candidates"]}
        best = max(teacher.values())
        worst = min(teacher.values())
        for name, model in [("base", None), *sorted(candidates[r].items())]:
            key = f"{row['index']}/{name}"
            if key in done:
                continue
            head = model
            move, scores, timing = query(
                cores["new" if model else "base"], head, root, "depth", 2, True
            )
            complete = (
                timing["status"] == "complete" and scores.keys() == teacher.keys()
            )
            if complete:
                pairs = [
                    (a, b)
                    for a, b in combinations(scores, 2)
                    if teacher[a] != teacher[b]
                ]
                concordant = sum(
                    (scores[a] - scores[b]) * (teacher[a] - teacher[b]) > 0
                    for a, b in pairs
                )
            else:
                pairs = []
                concordant = 0
            loss = best - teacher[move] if complete else best - worst
            result = {
                "id": key,
                "rule": r,
                "family": row["family"],
                "quality": row["quality"],
                "model": name,
                "loss": loss,
                "scaled": loss / max(1, best - worst) if complete else 1.0,
                "missed": int(
                    row["quality"] == "A"
                    and best > 0
                    and (not complete or teacher[move] <= 0)
                ),
                "optimal": int(complete and not loss),
                "ordered": concordant,
                "pairs": len(pairs),
                "complete": int(complete),
                "nodes": timing["nodes"],
                "ms": timing["ms"],
            }
            emit(journal, result)
            recorded.append(result)
    totals = defaultdict(Counter)
    for r in recorded:
        if r["id"] == "manifest":
            continue
        t = totals[r["rule"], r["model"], r["quality"]]
        t["n"] += 1
        t.update(
            {
                k: r[k]
                for k in (
                    "loss",
                    "scaled",
                    "missed",
                    "optimal",
                    "ordered",
                    "pairs",
                    "complete",
                    "nodes",
                    "ms",
                )
            }
        )
    for t in totals.values():
        t["scaled"] /= t["n"]
    for rule, item in frozen["rules"].items():
        works = candidates[rule]
        stats = {
            k: {q: totals[rule, k, q] for q in ("A", "B")} for k in ["base", *works]
        }
        baseline = stats["base"]

        def risk(k):
            return (
                sum(s["scaled"] for s in stats[k].values()) / 2,
                len(works[k]["weights"]),
                k,
            )

        full = [k for k in works if k.endswith("/1.0")]
        valid = [
            k
            for k in full
            if all(
                t["n"] > 0
                and t["complete"] == t["n"]
                and t["scaled"] <= baseline[q]["scaled"] + 0.025
                and t["missed"] <= baseline[q]["missed"]
                for q, t in stats[k].items()
            )
        ]
        chosen = min(valid or full, key=risk)
        improvement = sum(v["scaled"] for v in baseline.values()) / 2 - risk(chosen)[0]
        item["surrogate_candidate"] = item["candidate"]
        item.update(
            candidate=chosen,
            model=works[chosen],
            eligible=bool(valid) and improvement >= 0.015,
            improvement=improvement,
            native_selection=stats,
        )
        print(rule, chosen, item["eligible"], round(improvement, 5), flush=True)
    weights = {rule: info["model"] for rule, info in frozen["rules"].items()}
    frozen["asset_id"] = (
        "exf02-"
        + sha256(
            json.dumps(weights, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    )
    frozen["minimax_sha256"] = sha256(args.minimax.read_bytes()).hexdigest()
    from reversi_ex.storage.json_files import write_json

    write_json(args.output, frozen)


def read_records(path):
    rows = []
    with path.open("rb+") as stream:
        while True:
            offset = stream.tell()
            line = stream.readline()
            if not line:
                break
            if line.endswith(b"\n"):
                rows.append(json.loads(line))
                continue
            # Discard only the uncommitted tail after an interrupted write.
            stream.truncate(offset)
            break
    if not rows:
        raise ValueError("Checkpoint has no complete experiment manifest")
    return rows


def emit(path, row):
    with path.open("a") as stream:
        print(json.dumps(row, separators=(",", ":")), file=stream, flush=True)


def screens(args, cores, heads, rows, done):
    conditions = (
        ("depth", 2),
        ("depth", 3),
        ("nodes", 2048),
        ("time", 100),
        ("time", 400),
    )
    if args.action == "product":
        conditions = (("time", 2400), ("time", 6000))
    if args.action == "ablation":
        conditions = (("depth", 2), ("depth", 3))
        rows = [r for r in rows if r["rule"] == "least"]
    for r in rows:
        root = study["root_of"](r)
        y = {tuple(c["move"]): c["teacher_score"] for c in r["candidates"]}
        best = max(y.values())
        for kind, budget in conditions:
            models = ["base", "fit"]
            # Explicitly re-search the incremental local alternative at matched
            # depth even if it did not win the rules' static selection step.
            if kind == "depth" and not heads[root.victory]["fit"]["form"] == "pv-lines":
                models.append("local")
            if args.action == "ablation":
                models = ["base", "global", "lines", "fit"]
            if r["index"] % 2:
                models.reverse()
            for model in models:
                key = f"{r['index']}/{kind}/{budget}/{model}"
                if key in done:
                    continue
                head = None if model == "base" else heads[root.victory][model]
                core = cores["base" if model == "base" else "new"]
                move, _, run = query(core, head, root, kind, budget)
                emit(
                    args.output,
                    {
                        "id": key,
                        "root": r["index"],
                        "family": r["family"],
                        "rule": r["rule"],
                        "quality": r["quality"],
                        "kind": kind,
                        "budget": budget,
                        "model": model,
                        "move": move,
                        **run,
                        "loss": best - y[move] if move in y else None,
                        "best": best,
                        "missed": best > 0 >= y[move]
                        if r["quality"] == "A" and move in y
                        else None,
                        "scaled": (best - y[move]) / max(1, best - min(y.values()))
                        if move in y
                        else None,
                    },
                )


def game_plan(action):
    if action in ("veryhard-games", "master-games"):
        for series in range(2):
            budget = 2400 if action == "veryhard-games" else 6000
            yield (
                budget,
                "standard",
                Victory.LEAST,
                series,
                f"exf02-product|2026112727|standard|least|{series}",
            )
    elif action == "control-games":
        for family in ("standard", "irregular"):
            for series in range(2):
                yield (
                    400,
                    family,
                    Victory.LEAST,
                    series,
                    f"exf02-compute|2026112729|{family}|least|{series}",
                )
    elif action == "growth":
        for family in ("standard", "irregular"):
            for series in range(2):
                yield (
                    400,
                    family,
                    Victory.LEAST,
                    series,
                    f"exf02-growth|2026112728|{family}|least|{series}",
                )
    elif action == "confirm":
        for family in ("standard", "irregular"):
            for series in range(4):
                yield (
                    400,
                    family,
                    Victory.LEAST,
                    series,
                    f"exf02-confirmation|2026112713|{family}|least|{series}",
                )
    else:
        for budget in (100, 400):
            for family in ("standard", "irregular"):
                for rule in Victory:
                    yield (
                        budget,
                        family,
                        rule,
                        None,
                        f"exf02|2026112702|{family}|{rule}",
                    )


def game_start(family, rule, name, plies=8):
    seed = int.from_bytes(sha256(name.encode()).digest()[:8], "big")
    rng = Random(seed)
    start = generate["start_position"](family, rule, rng, seed, monotonic() + 5)
    for _ in range(plies):
        start = resolve_turn(start).position
        start = apply_move(start, rng.choice(legal_moves(start)).coordinate)[0]
    return seed, start


def games(args, cores, heads, done):
    for budget, family, rule, series, name in game_plan(args.action):
        product = args.action in ("veryhard-games", "master-games")
        seed, start = game_start(family, rule, name, 12 if product else 8)
        profile = (
            resolve_profile("ex", "master")
            if args.action == "master-games"
            else PROFILE
        )
        cap = (125 if budget == 2400 else 300) if product else 60
        for color in (Cell.BLACK, Cell.WHITE):
            key = f"{budget}/{family}/{rule}/{color.name}" + (
                f"/{series}" if series is not None else ""
            )
            if key in done:
                continue
            root = start
            begin = monotonic()
            counts = Counter()
            history = []
            totals = Counter()
            outcome = None
            while monotonic() - begin < cap:
                resolved = resolve_turn(root)
                if resolved.result is not None:
                    outcome = resolved.result
                    break
                root = resolved.position
                model = "fit" if root.side_to_move is color else "base"
                packed = (
                    heads[rule]["fit"] if model == "fit" else heads[rule].get("small")
                )
                core = cores["new" if packed is not None else "base"]
                move, _, t = query(
                    core,
                    packed,
                    root,
                    "time",
                    budget,
                    profile=profile,
                    stop_at=begin + cap,
                )
                counts[f"{model}/{t['backend']}/{t['status']}"] += 1
                totals[model] += t["ms"]
                if t["completed_ms"] is not None:
                    totals[model + "/completed_ms"] += t["completed_ms"]
                    counts["completion_time_samples/" + model] += 1
                totals[model + "/cpu_ms"] += t["cpu_ms"]
                totals[model + "/native_ms"] += t["native_ms"]
                counts["over_budget/" + model] += t["ms"] > budget
                counts["moves/" + model] += 1
                counts["fallback"] += t["fallback"]
                if move is None:
                    break
                history.append(move)
                root = apply_move(root, move)[0]
            emit(
                args.output,
                {
                    "id": key,
                    "seed": seed,
                    "series": series,
                    "family": family,
                    "rule": rule,
                    "color": color.name,
                    "budget": budget,
                    "start": start.position_hash,
                    "status": "complete" if outcome else "incomplete",
                    "score": None
                    if not outcome
                    else 0.5
                    if outcome.winner is None
                    else int(outcome.winner is color),
                    "counts": counts,
                    "ms": totals,
                    "seconds": monotonic() - begin,
                    "game_cap_seconds": cap,
                    "moves": history,
                    "final_black": root.stones.count(Cell.BLACK),
                    "final_white": root.stones.count(Cell.WHITE),
                    "difficulty": profile.difficulty_id,
                    "affinity": sorted(os.sched_getaffinity(0))
                    if hasattr(os, "sched_getaffinity")
                    else None,
                },
            )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "action",
        choices=(
            "parity",
            "screen",
            "games",
            "select",
            "product",
            "cost",
            "confirm",
            "veryhard-games",
            "master-games",
            "growth",
            "control-games",
            "ablation",
        ),
    )
    p.add_argument("--base", required=True, type=Path)
    p.add_argument("--library", required=True, type=Path)
    p.add_argument("--asset", required=True, type=Path)
    p.add_argument("--minimax", type=Path)
    p.add_argument("--small-asset", type=Path)
    p.add_argument("--frozen-study", type=Path)
    p.add_argument("--skip", type=int, default=0)
    p.add_argument("--data", required=True, type=Path)
    p.add_argument("--per-stratum", type=int, default=3)
    p.add_argument("--output", required=True, type=Path)
    args = p.parse_args()
    fit = json.loads(args.asset.read_bytes())
    cores = {"base": NativeExCore(args.base), "new": NativeExCore(args.library)}
    if args.action == "select":
        native_selection(args, cores, fit)
        return
    heads = {
        r: {"fit": info["model"], "local": info["line_alternative"]}
        for r, info in fit["rules"].items()
    }
    plan = {
        "id": "manifest",
        "action": args.action,
        "fit": sha256(args.asset.read_bytes()).hexdigest(),
        "asset_id": fit.get("asset_id"),
        "data": data_digest(args.data, fit["source_root_cap"]),
        "builds": {
            k: sha256(p.read_bytes()).hexdigest()
            for k, p in (("base", args.base), ("library", args.library))
        },
        "cap": fit["source_root_cap"],
        "per_stratum": args.per_stratum,
        "skip": args.skip,
    }
    if args.action == "ablation":
        w = heads["least"]["fit"]["weights"]
        for label, local in (("global", False), ("lines", True)):
            heads["least"][label] = {
                "weights": {k: v for k, v in w.items() if (int(k) >= 8) == local}
            }
    if args.action == "control-games":
        trained = heads["least"]["fit"]
        heads["least"]["fit"] = dict(trained, output_mix=1)
        heads["least"]["small"] = dict(trained, output_mix=0)
        plan["frozen_study_sha256"] = sha256(args.frozen_study.read_bytes()).hexdigest()
        plan["reference_description"] = (
            "Full D1-B global and local calculations in both arms; reference applies zero final residual"
        )
    if args.action == "growth":
        small = json.loads(args.small_asset.read_bytes())
        if small["source_root_cap"] != 1000 or fit["source_root_cap"] != 10000:
            raise ValueError("Growth requires frozen D1-A and D1-B heads")
        if heads["least"]["fit"] != fit["rules"]["least"]["models"]["pv-lines@1.0/1.0"]:
            raise ValueError("Growth comparison changes the frozen model architecture")
        heads["least"]["small"] = small["rules"]["least"]["models"]["pv-lines@1.0/1.0"]
        plan["reference_asset"] = sha256(args.small_asset.read_bytes()).hexdigest()
        plan["reference_description"] = "D1-A pv-lines lambda 1, same research DLL"
    if args.output.exists():
        log = read_records(args.output)
        if log[0] != plan:
            raise ValueError("Different frozen model or comparison plan.")
    else:
        emit(args.output, plan)
        log = []
    done = {r["id"] for r in log}
    rows = selected(
        args.data,
        fit["source_root_cap"],
        1 if args.action == "product" else args.per_stratum,
        skip=args.skip,
        product=args.action == "product",
    )
    if args.action == "control-games" and "control-check" not in done:
        original = NativeExCore(args.frozen_study)
        checked = 0
        for row in rows:
            if row["rule"] != "least":
                continue
            root = study["root_of"](row)
            for kind, core, model in (
                ("small", cores["base"], None),
                ("fit", original, trained),
            ):
                _, expected, _ = query(core, model, root, "depth", 2, True)
                _, observed, _ = query(
                    cores["new"], heads["least"][kind], root, "depth", 2, True
                )
                if not expected or observed != expected:
                    raise ValueError("Cost-control DLL differs at an endpoint")
                checked += len(expected)
        emit(
            args.output,
            {"id": "control-check", "depth": 2, "candidate_values": checked},
        )
    if args.action == "control-games" and "control-cost" not in done:
        ratios = []
        nodes = 0
        for row in rows:
            if row["rule"] != "least":
                continue
            root = study["root_of"](row)
            times = defaultdict(list)
            for rep in range(9):
                order = (
                    ("fit", "small") if (rep + row["index"]) % 2 else ("small", "fit")
                )
                pair = []
                for head in order:
                    _, _, timing = query(
                        cores["new"], heads["least"][head], root, "depth", 1, True
                    )
                    pair.append(timing["nodes"])
                    if rep:
                        times[head].append(timing["ms"])
                if pair[0] != pair[1]:
                    raise ValueError("Different node counts for full-cost endpoints")
            nodes += 8 * pair[0]
            ratios.append(median(times["fit"]) / median(times["small"]))
        emit(
            args.output,
            {
                "id": "control-cost",
                "roots": len(ratios),
                "nodes_each": nodes,
                "median_fit_zero_ratio": median(ratios),
                "p95_fit_zero_ratio": quantiles(ratios, n=20, method="inclusive")[18],
            },
        )
    if args.action == "parity":
        if "parity" not in done:
            emit(args.output, {"id": "parity", "counts": parity(cores, heads, rows)})
    elif args.action == "cost":
        if "cost" not in done:
            emit(args.output, {"id": "cost", "groups": costs(cores, heads, rows)})
    elif args.action in ("screen", "product", "ablation"):
        screens(args, cores, heads, rows, done)
    else:
        games(args, cores, heads, done)


if __name__ == "__main__":
    main()
