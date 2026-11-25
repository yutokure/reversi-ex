"""Distill full-root teacher preferences through the actual two-ply minimax frontier."""

import argparse
from collections import Counter
from hashlib import sha256
from itertools import combinations
import json
from pathlib import Path
from random import Random
from runpy import run_path
import sqlite3
import zlib

import numpy as np

from reversi_ex.ai.bitboard import BitBoard
from reversi_ex.ai.evaluation import Evaluation
from reversi_ex.domain import Cell, opponent
from reversi_ex.storage.json_files import write_json

study = run_path(str(Path(__file__).with_name("research-exf-distill.py")))


def frontier(row, *, lines=False):
    root = study["root_of"](row)
    board = BitBoard(root)
    mover = root.side_to_move
    evaluator = Evaluation(
        board, root.victory, 3, board.legal(Cell.BLACK), board.legal(Cell.WHITE)
    )
    moves, teacher, leaves, lengths, signs = [], [], [], [], []
    for c in sorted(row["candidates"], key=lambda c: (c["move"][1], c["move"][0])):
        coord = tuple(c["move"])
        bit = 1 << root.topology.index_at(coord)
        flips = board.flips(mover, bit)
        if not flips:
            raise ValueError("Illegal teacher candidate")
        undo = board.make(mover, bit, flips)
        reply = opponent(mover)
        legal = board.legal(reply)
        if not legal:
            reply = mover
            legal = board.legal(reply)
        start = len(leaves)
        if not legal:
            leaves.append(
                study["features_at"](
                    root, evaluator, reply, lines=lines, include_terminal=True
                )
            )
        while legal:
            bit = legal & -legal
            legal ^= bit
            child = board.make(reply, bit, board.flips(reply, bit))
            leaves.append(
                study["features_at"](
                    root, evaluator, opponent(reply), lines=lines, include_terminal=True
                )
            )
            board.unmake(child)
        board.unmake(undo)
        moves.append(coord)
        teacher.append(c["teacher_score"])
        lengths.append(len(leaves) - start)
        # A forced pass can give the root player the second placement.
        signs.append(-1 if reply is mover else 1)
    if len(moves) != board.legal(mover).bit_count():
        raise ValueError("Incomplete teacher root")
    return dict(
        x=np.stack(leaves), lengths=lengths, signs=signs, y=teacher, moves=moves
    )


def source_digest(lines):
    digest = sha256()
    for line in lines:
        digest.update(line)
    return digest.hexdigest()


def materialize(args):
    # Bound the all-reply experiment; preserve each retained complete sibling set.
    with args.data.open("rb") as stream:
        raw = [line for _, line in zip(range(args.roots), stream, strict=False)]
    if len(raw) != args.roots or not raw[-1].endswith(b"\n"):
        raise ValueError("Requested D1 prefix incomplete")
    db = sqlite3.connect(args.cache)
    db.execute("CREATE TABLE IF NOT EXISTS version (plan TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS finished (expected INTEGER)")
    plan = json.dumps([1, args.roots, source_digest(raw)])
    old = db.execute("SELECT plan FROM version").fetchone()
    if old and old[0] != plan:
        raise ValueError("Frontier checkpoint has a different source or budget")
    if not old:
        db.execute("INSERT INTO version VALUES(?)", (plan,))
    db.execute(
        "CREATE TABLE IF NOT EXISTS sets (idx INTEGER PRIMARY KEY, meta TEXT, features BLOB)"
    )
    db.commit()
    seen = {r[0] for r in db.execute("SELECT idx FROM sets")}
    total = Counter()
    for line in raw:
        row = json.loads(line)
        if row["split"] == "test" or study["partition"](row) == "check":
            continue
        if (
            row["quality"] not in ("A", "B")
            or len(row["root"]) * len(row["root"][0]) > 256
        ):
            continue
        if len({c["teacher_score"] for c in row["candidates"]}) < 2:
            continue
        total[(row["rule"], row["quality"])] += 1
        if row["index"] in seen:
            continue
        item = frontier(row)
        x = item.pop("x")
        item.update(
            {
                k: row[k]
                for k in (
                    "index",
                    "seed",
                    "game_id",
                    "quality",
                    "rule",
                    "split",
                    "family",
                )
            }
        )
        db.execute(
            "INSERT INTO sets VALUES(?,?,?)",
            (row["index"], json.dumps(item), zlib.compress(x.tobytes(), 1)),
        )
        if sum(total.values()) % 20 == 0:
            db.commit()
    expected = sum(total.values())
    if db.execute("SELECT COUNT(*) FROM sets").fetchone()[0] != expected:
        raise ValueError("Incomplete frontier extraction")
    db.execute("DELETE FROM finished")
    db.execute("INSERT INTO finished VALUES(?)", (expected,))
    db.commit()
    print(total)


def packed(rows):
    x, lengths, signs, aa, bb, weights, numeric, margins = (
        [],
        [],
        [],
        [],
        [],
        [],
        [],
        [],
    )
    seen = set()
    for r in rows:
        if r["game_id"] in seen:
            raise ValueError("Duplicate training game")
        seen.add(r["game_id"])
        y = np.array(r["y"])
        pairs = [
            (i, j) if y[i] > y[j] else (j, i)
            for i, j in combinations(range(len(y)), 2)
            if y[i] != y[j]
        ]
        if len(pairs) > 24:
            pairs = Random(r["seed"]).sample(pairs, 24)
        a, b = np.array(pairs).T
        aa.extend(a + len(lengths))
        bb.extend(b + len(lengths))
        weights.extend([(1.0 if r["quality"] == "A" else 0.5) / len(a)] * len(a))
        numeric.extend([r["quality"] == "B"] * len(a))
        margins.extend((y[a] - y[b]) / 128 if r["quality"] == "B" else np.zeros(len(a)))
        x.append(r["x"])
        lengths.extend(r["lengths"])
        signs.extend(r["signs"])
    X = np.vstack(x).astype(float)
    lens = np.array(lengths)
    offsets = np.cumsum(np.r_[0, lens[:-1]])
    return (
        X[:, 0],
        X[:, 1:],
        offsets,
        lens,
        np.repeat(signs, lens),
        np.array(aa),
        np.array(bb),
        np.array(weights) / sum(weights),
        np.array(numeric),
        np.array(margins),
    )


def principal(base, X, w, offsets, lens, signs):
    delta = X @ w
    value = base + np.clip(delta, -384, 384)
    fixed = np.abs(base) > 8191
    value = np.where(fixed, base, np.clip(value, -8191, 8191))
    # v3 integer rounding is applied at inference. Use a straight-through
    # derivative for rounding; closed clamp and terminal leaves have no gradient.
    order = np.rint(value) * signs
    optimum = np.minimum.reduceat(order, offsets)
    match = order == np.repeat(optimum, lens)
    ids = np.arange(len(value))
    active = np.minimum.reduceat(np.where(match, ids, len(value)), offsets)
    grad = (
        (np.abs(delta[active]) < 384) & ~fixed[active] & (np.abs(value[active]) < 8191)
    )
    return np.rint(value[active]), X[active] * grad[:, None], active


def learn(rows):
    base, X, offsets, lens, signs, a, b, wt, B, margin = packed(rows)
    zero = np.zeros(X.shape[1])
    _, start, first = principal(base, X, zero, offsets, lens, signs)
    scale = np.maximum(
        0.025, np.sqrt(np.average((start[a] - start[b]) ** 2, axis=0, weights=wt))
    )
    w = zero.copy()
    for _ in range(100):
        values, g, _ = principal(base, X, w * 128 / scale, offsets, lens, signs)
        z = (values[a] - values[b]) / 128
        gradient = -1 / (1 + np.exp(np.clip(z, -40, 40))) + 0.4 * B * np.clip(
            z - margin, -1, 1
        )
        w -= 0.10 * (((g[a] - g[b]) / scale).T @ (wt * gradient) + 0.15 * w)
    weights = np.clip(w * 128 / scale, -8192, 8192)
    _, _, last = principal(base, X, weights, offsets, lens, signs)
    return weights, int(np.sum(first != last)), len(first)


def measure(rows, w):
    totals = {}
    changed = 0
    replies = 0
    for row in rows:
        x = row["x"]
        lens = np.array(row["lengths"])
        offsets = np.cumsum(np.r_[0, lens[:-1]])
        signs = np.repeat(row["signs"], lens)
        vals, _, ids = principal(x[:, 0], x[:, 1:], w, offsets, lens, signs)
        _, _, old = principal(x[:, 0], x[:, 1:], np.zeros(8), offsets, lens, signs)
        changed += int(np.sum(ids != old))
        replies += len(ids)
        study["add_choice"](totals, row, vals)
    for t in totals.values():
        t["scaled"] /= t["n"]
    return totals, changed, replies


def fit(args):
    db = sqlite3.connect(args.cache)
    rows = []
    for meta, blob in db.execute("SELECT meta,features FROM sets ORDER BY idx"):
        r = json.loads(meta)
        r["x"] = np.frombuffer(zlib.decompress(blob), dtype=np.float32).reshape(-1, 9)
        rows.append(r)
    complete = db.execute("SELECT expected FROM finished").fetchone()
    if not complete or complete[0] != len(rows):
        raise ValueError("Re-run prepare to finish the frozen frontier before fitting")
    if len(rows) < 100:
        raise ValueError("Too few teacher sets")
    result = json.loads(args.parent_asset.read_bytes())
    result["parent_asset_sha256"] = sha256(args.parent_asset.read_bytes()).hexdigest()
    result["frontier_source"] = json.loads(
        db.execute("SELECT plan FROM version").fetchone()[0]
    )
    for rule, info in result["rules"].items():
        tr = [r for r in rows if r["rule"] == rule and r["split"] == "train"]
        tune = [r for r in rows if r["rule"] == rule and r["split"] == "tune"]
        tr.sort(key=lambda r: sha256(("d1-curve|" + r["game_id"]).encode()).hexdigest())
        baseline, *_ = measure(tune, np.zeros(8))
        info.update(
            former_candidate=info["candidate"],
            baseline=baseline,
            reports={},
            train_games=len(tr),
            tuning_games=len(tune),
        )
        contenders = {}
        for fraction in (0.125, 0.25, 0.5, 1.0):
            subset = tr[: max(1, round(fraction * len(tr)))]
            w, changed, candidates = learn(subset)
            for mix in (0.25, 0.5, 1.0) if fraction == 1 else (0.5,):
                name = f"minimax@{mix}/{fraction}"
                values, ct, nt = measure(tune, w * mix)
                info["reports"][name] = dict(
                    games=len(subset),
                    values=values,
                    train_swaps=changed,
                    train_candidates=candidates,
                    tune_swaps=ct,
                    tune_candidates=nt,
                )
                contenders[name] = dict(
                    weights={str(i): round(float(v * mix), 8) for i, v in enumerate(w)},
                    form="minimax",
                    mix=mix,
                )

        def key(k):
            return sum(
                t["scaled"] for t in info["reports"][k]["values"].values()
            ) / len(baseline)

        full = [k for k in contenders if k.endswith("/1.0")]
        valid = [
            k
            for k in full
            if all(
                info["reports"][k]["values"][q]["scaled"] <= v["scaled"] + 0.025
                and info["reports"][k]["values"][q]["missed"] <= v["missed"]
                for q, v in baseline.items()
            )
        ]
        chosen = min(valid or full, key=key)
        improve = sum(v["scaled"] for v in baseline.values()) / len(baseline) - key(
            chosen
        )
        info.update(
            candidate=chosen,
            improvement=improve,
            eligible=bool(valid) and improve >= 0.015,
            model=contenders[chosen],
            models=contenders,
        )
        print(rule, chosen, improve, info["reports"][chosen])
    write_json(args.output, result)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("prepare", "fit"))
    p.add_argument("--data", type=Path)
    p.add_argument("--cache", type=Path, required=True)
    p.add_argument("--roots", type=int, default=3000)
    p.add_argument("--parent-asset", type=Path)
    p.add_argument("--output", type=Path)
    a = p.parse_args()
    (materialize if a.action == "prepare" else fit)(a)
