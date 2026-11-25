"""Screen frozen C++ residuals in one worker, with a resumable JSONL experiment log."""

import argparse
from collections import Counter
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from random import Random
from runpy import run_path
from time import monotonic, process_time
from unittest.mock import patch

from reversi_ex.ai.ex_core import NativeExCore
from reversi_ex.ai.profiles import resolve_profile
from reversi_ex.ai.result import CandidateRange
from reversi_ex.ai.search import SearchMetrics, search_ex
from reversi_ex.domain import Cell, Mode, Victory, apply_move, initial_position, legal_moves, resolve_turn
from reversi_ex.storage.legacy_board import parse_legacy_board

PROFILE = resolve_profile("ex", "very_hard")
PYSCREEN = run_path(str(Path(__file__).with_name("research-exrr-screen.py")))
ASSET = Path(__file__).resolve().parents[1] / "assets/experiments/exrr-residual-screen.json"


def run_turn(core, board, budget, depth=None, scope=CandidateRange.BEST_MOVE):
    metrics = SearchMetrics()
    with patch("reversi_ex.ai.native_search.available_core", return_value=core):
        profile = replace(PROFILE, budget_ms=budget)
        cpu, start = process_time(), monotonic()
        result = search_ex(board, profile, fixed_depth=depth, candidate_range=scope,
                           deadline=start + budget/1000, metrics=metrics)
        total, spent = (monotonic()-start)*1000, (process_time()-cpu)*1000
    return result, {"nodes": metrics.nodes, "total_ms": total, "cpu_ms": spent,
                    "completed_ms": metrics.completed_ms, "depth": result.depth, "status": result.status,
                    "backend": result.backend, "fallback": result.source == "fallback" or
                    result.backend != "ex-native-generic-v2", "overrun_ms": max(0, total-budget)}


def tuning(data):
    for row in data["games"]:
        if row["status"] == "complete" and row["split"] == "tune":
            root = parse_legacy_board("\n".join(row["root"]), side_to_move=Cell[row["turn"]],
                                      victory=Victory(row["rule"]))
            yield row, root


def parity(cores, data):
    info = json.loads(ASSET.read_bytes())["rules"]
    totals = Counter()
    for row, root in tuning(data):
        head = {**info[root.victory], "asset_id": "research-cheap-residual", "shortlist": info[root.victory]["cheap_shortlist"]}
        _, strength = head["shortlist"].split("@")
        weights = [float(strength) * head["corrections"]["cheap"][str(i)] for i in range(7)]
        for name, core in cores.items():
            result, _ = run_turn(core, root, 4000, 1, CandidateRange.ALL_CANDIDATES)
            source = {tuple(c["move"]): c for c in row["candidates"]}
            for candidate in result.candidates:
                c = source[candidate.move]
                if c["terminal"]:
                    continue
                correction = sum(weights[i] * c["cheap"][str(i)] for i in range(7)) if name == "residual" else 0
                expected = max(-8191, min(8191, round(c["v3"] + correction)))
                if candidate.score != expected:
                    raise ValueError((root.position_hash, c["move"], name, expected, candidate))
                totals["depth1_" + name] += 1
        # Compare both plies and forced-pass handling against the actual
        # Python search, including its root-dependent evaluation context.
        cls = PYSCREEN["candidate_type"](head, root)
        with patch.object(PYSCREEN["search"], "Evaluation", cls):
            python = search_ex(root, replace(PYSCREEN["PROFILE"], budget_ms=4000), fixed_depth=2)
        native, _ = run_turn(cores["residual"], root, 4000, 2, CandidateRange.ALL_CANDIDATES)
        values = lambda result: {c.move: (c.score, c.value_kind, c.completeness) for c in result.candidates}
        if values(python) != values(native):
            raise ValueError(("depth2", row["seed"], values(python), values(native)))
        totals["depth2_candidates"] += len(native.candidates)
        totals["roots"] += 1
    print(json.dumps(totals))


def tempo_ablation(data):
    # Post-hoc diagnosis on tuning only. Re-run depth-three search with the
    # parity coefficient removed, retaining every other learned coefficient.
    head = json.loads(ASSET.read_bytes())["rules"]["least"]
    head.update(shortlist=head["cheap_shortlist"], asset_id="research-cheap-minus-tempo")
    head["corrections"]["cheap"]["2"] = 0
    for row, root in tuning(data):
        if root.victory != Victory.LEAST:
            continue
        with patch.object(PYSCREEN["search"], "Evaluation", PYSCREEN["candidate_type"](head, root)):
            result = search_ex(root, replace(PYSCREEN["PROFILE"], budget_ms=4000), fixed_depth=3,
                               candidate_range=CandidateRange.BEST_MOVE)
        scores = {tuple(c["move"]): c["teacher_score"] for c in row["candidates"]}
        move = result.candidates[0].move
        print(json.dumps({"case": row["seed"], "stage": row["stage"], "move": move,
                          "loss": max(scores.values()) - scores[move]}))


def cost(cores, data, done):
    # Depth-one, all-candidate traversal visits the same children regardless
    # of their scores. Includes native setup, one callback and line decoding.
    for row, root in tuning(data):
        key = str(row["seed"])
        if key in done:
            continue
        cpu = Counter()
        samples = Counter()
        nodes = {}
        for repeat in range(32):
            for name in (tuple(cores) if repeat % 2 else tuple(reversed(cores))):
                collected = []
                start = process_time()
                status = cores[name].search_midgame(root, deadline=monotonic() + 4, depth_limit=1, fixed=True,
                                                    all_candidates=True, on_snapshot=lambda _, s: collected.append(s))
                elapsed = (process_time() - start) * 1000
                if status != "complete" or len(collected) != 1:
                    raise ValueError("The fixed evaluation-cost traversal was interrupted.")
                nodes[name] = collected[0].nodes
                if repeat >= 2:
                    cpu[name] += elapsed
                    samples[name] += 1
        if len(set(nodes.values())) != 1:
            raise ValueError("Unequal node counts in the cost comparison.")
        yield {"id": key, "rule": row["rule"], "stage": row["stage"], "nodes": nodes["base"],
               "cpu_ms": cpu, "repeats": samples}


def screen(cores, data, done):
    for index, (row, root) in enumerate(tuning(data)):
        teachers = {tuple(c["move"]): c["teacher_score"] for c in row["candidates"]}
        best = max(teachers.values())
        for depth, budget in ((3, 4000), (None, 100), (None, 400)):
            for name in (tuple(cores) if index % 2 else tuple(reversed(cores))):
                key = f"{row['seed']}-{name}-{depth}-{budget}"
                if key in done:
                    continue
                result, stats = run_turn(cores[name], root, budget, depth)
                move = result.candidates[0].move if result.candidates else None
                chosen = teachers.get(move)
                yield {"id": key, "build": name, "case": row["seed"], "family": row["family"],
                       "rule": row["rule"], "stage": row["stage"], "scale": row["scale"], "fixed": depth,
                       "budget_ms": budget, "move": move, "loss": None if chosen is None else best-chosen,
                       "missed_win": chosen is not None and row["quality"] == "A" and best > 0 >= chosen, **stats}


def games(cores, done):
    for seed in (2026112580, 2026112581):
        rng = Random(seed)
        root = initial_position(Mode.NORMAL, 8, 8)
        for _ in range(8):
            node = resolve_turn(root).position
            root = apply_move(node, rng.choice(legal_moves(node)).coordinate)[0]
        for budget in (100, 400):
            for rule in Victory:
                for color in (Cell.BLACK, Cell.WHITE):
                    key = f"{seed}-{budget}-{rule}-{color.name}"
                    if key in done:
                        continue
                    board = replace(root, victory=rule)
                    stats = {name: Counter() for name in cores}
                    while (turn := resolve_turn(board)).result is None:
                        board = turn.position
                        name = "residual" if color == board.side_to_move else "base"
                        result, item = run_turn(cores[name], board, budget)
                        for field in ("nodes", "total_ms", "cpu_ms", "completed_ms", "fallback", "overrun_ms"):
                            stats[name][field] += item[field]
                        stats[name]["max_overrun_ms"] = max(stats[name]["max_overrun_ms"], item["overrun_ms"])
                        stats[name]["status_" + item["status"]] += 1
                        if not result.candidates:
                            break
                        board = apply_move(board, result.candidates[0].move)[0]
                    end = resolve_turn(board).result
                    yield {"id": key, "seed": seed, "root": root.position_hash, "rule": rule.value,
                           "budget_ms": budget, "color": color.name, "stats": stats, "complete": end is not None,
                           "score": None if end is None else 0.5 if end.winner is None else int(end.winner == color),
                           "black_minus_white": board.stones.count(Cell.BLACK) - board.stones.count(Cell.WHITE)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("parity", "screen", "games", "cost", "tempo-ablation"))
    parser.add_argument("--base", required=True, type=Path)
    parser.add_argument("--residual", required=True, type=Path)
    parser.add_argument("--candidates", type=Path)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if args.mode != "games" and not args.candidates:
        parser.error("Candidate comparison data are needed for parity and screen.")
    data = json.loads(args.candidates.read_bytes()) if args.candidates else {}
    cores = {name: NativeExCore(getattr(args, name)) for name in ("base", "residual")}
    if args.mode == "tempo-ablation":
        tempo_ablation(data)
        return
    if args.mode == "parity":
        parity(cores, data)
        return
    if not args.out:
        parser.error("Use --out for checkpointed screens and games.")
    identity = {name: sha256(getattr(args, name).read_bytes()).hexdigest() for name in cores}
    identity.update(mode=args.mode, asset=sha256(ASSET.read_bytes()).hexdigest(),
                    candidates=sha256(args.candidates.read_bytes()).hexdigest() if args.candidates else None)
    previous = [json.loads(line) for line in args.out.read_text().splitlines()] if args.out.exists() else []
    if previous and previous[0] != identity:
        raise ValueError("Checkpoint configuration differs.")
    done = {row["id"] for row in previous[1:]}
    with args.out.open("a", encoding="utf-8") as stream:
        if not previous:
            print(json.dumps(identity), file=stream, flush=True)
        rows = games(cores, done) if args.mode == "games" else (
            cost(cores, data, done) if args.mode == "cost" else screen(cores, data, done)
        )
        for row in rows:
            print(json.dumps(row), file=stream, flush=True)


if __name__ == "__main__":
    main()
