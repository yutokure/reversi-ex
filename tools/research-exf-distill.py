"""Fit v3-point residuals to deep teacher decisions along shallow search PVs (research only)."""

import argparse
from collections import Counter
from functools import lru_cache
from hashlib import sha256
from itertools import combinations
import json
from pathlib import Path
from random import Random
import sqlite3
from time import monotonic, process_time, sleep
import zlib

import numpy as np

from reversi_ex.ai.bitboard import BitBoard
from reversi_ex.ai.evaluation import Evaluation
from reversi_ex.ai.ex_core import NativeExCore
from reversi_ex.ai.pattern_v6 import _canonicalize
from reversi_ex.domain import Cell, Victory, opponent
from reversi_ex.storage.json_files import write_json
from reversi_ex.storage.legacy_board import parse_legacy_board

LINE_PREFIX = (1 << 20) | (3 << 18)
CANON = [_canonicalize(1, raw) for raw in range(1024)]
CODES = sorted({code for code, sign in CANON if sign})
INDEX = np.array([CODES.index(code) if sign else 0 for code, sign in CANON])
SIGNS = np.array([sign for _, sign in CANON])
KEYS = list(range(8)) + [LINE_PREFIX | code for code in CODES]
WIDTH = len(KEYS) + 1
DIRECTIONS = ((1, 0), (0, 1), (1, 1), (1, -1))
FORMS = ("child", "pv", "pv-lines")


def root_of(row):
    return parse_legacy_board(
        "\n".join(row["root"]),
        side_to_move=Cell[row["turn"]],
        victory=Victory(row["rule"]),
    )


@lru_cache(maxsize=8)
def line_windows(width, height, walls):
    windows = []
    size = width * height
    for i, wall in enumerate(walls):
        if wall:
            continue
        x, y = i % width, i // width
        for dx, dy in DIRECTIONS:
            cells = []
            for step in range(-2, 3):
                px, py = x + dx * step, y + dy * step
                j = py * width + px if 0 <= px < width and 0 <= py < height else size
                cells.append(j if j < size and not walls[j] else size)
            if sum(j < size for j in cells) >= 2:
                windows.append(cells)
    return np.array(windows, dtype=np.int32).reshape(-1, 5)


def features_at(root, evaluator, side, *, lines, include_terminal):
    board = evaluator.board
    own_moves, other_moves = board.legal(side), board.legal(opponent(side))
    if not own_moves:
        if not other_moves:
            if not include_terminal:
                return None
            own, other = board.discs(root.side_to_move)
            discs = own.bit_count() - other.bit_count()
            utility = -discs if root.victory is Victory.LEAST else discs
            out = np.zeros(WIDTH if lines else 9, dtype=np.float32)
            out[0] = utility + 8192 * ((utility > 0) - (utility < 0))
            return out
        side, own_moves, other_moves = opponent(side), other_moves, own_moves
    sign = 1 if side is root.side_to_move else -1
    base = evaluator.score(side, own_moves, other_moves)
    mine, theirs = own_moves.bit_count(), other_moves.bit_count()
    mob = (mine - theirs) / (4 + mine + theirs)
    own, other = board.discs(side)
    anchors = board.geometry.anchors
    a, b = (own & anchors).bit_count(), (other & anchors).bit_count()
    discs = own.bit_count() - other.bit_count()
    phase = 1 - (board.empty & evaluator.active).bit_count() / max(
        1, evaluator.capacity
    )
    out = np.zeros(WIDTH if lines else 9, dtype=np.float32)
    out[:9] = (
        np.array(
            [
                base,
                mob,
                phase * mob,
                (a - b) / (2 + a + b),
                phase**2 * discs / (8 + abs(discs)),
                (
                    (own_moves & anchors).bit_count()
                    - (other_moves & anchors).bit_count()
                )
                / (1 + anchors.bit_count()),
                int(mine == 1) - int(theirs == 1),
                phase * (int(mine == 0) - int(theirs == 0)),
                base / 1024 * phase,
            ]
        )
        * sign
    )
    if lines and len(root.stones) <= 256:
        topo = root.topology
        windows = line_windows(topo.width, topo.height, topo.wall_mask)
        if len(windows):
            # Signed code counts use exactly the same orientations and denominators as LocalPatterns.
            stones = bytes(
                1 if board.black >> i & 1 else 2 if board.white >> i & 1 else 0
                for i in range(len(root.stones))
            ) + bytes([3])
            raw = np.frombuffer(stones, dtype=np.uint8)[windows] @ np.array(
                [1, 4, 16, 64, 256]
            )
            local = np.bincount(
                INDEX[raw], weights=SIGNS[raw], minlength=len(CODES)
            ) / len(windows)
            out[9:] = local * (1 if root.side_to_move is Cell.BLACK else -1)
    return out


def make_features(root, evaluator, pv):
    board = evaluator.board
    side = root.side_to_move
    undos = []
    try:
        for move in pv:
            if not board.legal(side):
                side = opponent(side)
            bit = 1 << root.topology.index_at(move)
            flips = board.flips(side, bit)
            if not flips:
                raise ValueError("Illegal reference PV.")
            undos.append(board.make(side, bit, flips))
            side = opponent(side)
        return features_at(root, evaluator, side, lines=True, include_terminal=False)
    finally:
        for undo in reversed(undos):
            board.unmake(undo)


def snapshot(core, root, *, depth, seconds, all_moves, fixed, nodes=0):
    snapshots = []
    start, cpu = monotonic(), process_time()
    status = core.search_midgame(
        root,
        deadline=start + seconds,
        depth_limit=depth,
        all_candidates=all_moves,
        fixed=fixed,
        node_limit=nodes,
        on_snapshot=lambda _, s: snapshots.append(s),
        endgame_mode=0 if fixed else 1,
    )
    return (
        snapshots[-1] if snapshots else None,
        {
            "status": status,
            "ms": 1000 * (monotonic() - start),
            "cpu_ms": 1000 * (process_time() - cpu),
        },
    )


def examples(core, row):
    root = root_of(row)
    s, _ = snapshot(core, root, depth=2, seconds=1.0, all_moves=True, fixed=True)
    if s is None or s.depth != 2 or s.selective or not s.candidates:
        return "no-completed-depth2", None
    board = BitBoard(root)
    evaluator = Evaluation(
        board, root.victory, 3, board.legal(Cell.BLACK), board.legal(Cell.WHITE)
    )
    teachers = {tuple(c["move"]): c for c in row["candidates"]}
    if set(teachers) != {c.move for c in s.candidates}:
        raise ValueError("Incomplete or mismatched root scope.")
    lines = s.candidates
    if row["split"] == "train" and len(lines) > 12:
        # Bounded, seed-only sample. Never preferentially keep the teacher or student winner.
        lines = Random(row["seed"]).sample(list(lines), 12)
    data = []
    label = []
    moves = []
    for c in lines:
        if c.terminal or len(c.pv) != 2:
            # Training can skip such siblings; validation compares all legal moves.
            if row["split"] != "train":
                return "mixed-or-short-pv", None
            continue
        child = make_features(root, evaluator, c.pv[:1])
        leaf = make_features(root, evaluator, c.pv)
        if child is None or leaf is None or abs(c.utility - leaf[0]):
            raise ValueError(
                (row["game_id"], c.move, c.utility, None if leaf is None else leaf[0])
            )
        data.append([child, leaf])
        label.append(teachers[c.move]["teacher_score"])
        moves.append(c.move)
    if len(set(label)) < 2:
        return "no-order", None
    return "ok", (np.asarray(data, dtype=np.float32), label, moves)


def connect(path):
    db = sqlite3.connect(path, timeout=60)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute(
        "CREATE TABLE IF NOT EXISTS roots (idx INTEGER PRIMARY KEY, status TEXT, meta TEXT, features BLOB)"
    )
    return db


def prepare(args):
    core = NativeExCore(args.base)
    db = connect(args.cache)
    db.execute(
        "CREATE TABLE IF NOT EXISTS recipe (baseline TEXT, complete INTEGER, digest TEXT)"
    )
    saved = db.execute("SELECT baseline,complete,digest FROM recipe").fetchone()
    baseline = sha256(args.base.read_bytes()).hexdigest()
    if saved and saved[0] != baseline:
        raise ValueError("Different frozen baseline in feature checkpoint")
    if not saved:
        if db.execute("SELECT COUNT(*) FROM roots").fetchone()[0]:
            raise ValueError(
                "Use a new checkpoint for legacy features without a source digest"
            )
        db.execute("INSERT INTO recipe VALUES(?,0,'')", (baseline,))
        db.commit()
    prior = saved[1] if saved else 0
    deadline = monotonic() + args.seconds
    digest = sha256()
    seen_games = set()
    seen_indexes = set()
    ordinal = 0

    def save():
        if ordinal >= prior:
            db.execute(
                "UPDATE recipe SET complete=?,digest=?", (ordinal, digest.hexdigest())
            )
            db.commit()

    with args.data.open("rb") as stream:
        while ordinal < max(args.roots, prior) and monotonic() < deadline:
            pos = stream.tell()
            line = stream.readline()
            if not line.endswith(b"\n"):
                stream.seek(pos)
                if not args.follow:
                    break
                sleep(1)
                continue
            digest.update(line)
            row = json.loads(line)
            ordinal += 1
            if row["game_id"] in seen_games or row["index"] in seen_indexes:
                raise ValueError("Duplicate source game or index")
            seen_games.add(row["game_id"])
            seen_indexes.add(row["index"])
            if ordinal <= prior:
                if ordinal == prior and digest.hexdigest() != saved[2]:
                    raise ValueError("Source prefix changed since last checkpoint")
                continue
            if row["split"] == "test":
                continue
            if row["split"] not in ("train", "tune"):
                raise ValueError("Invalid D1 split")
            if (row["quality"], row["scale"]) not in {
                ("A", "rule-disc-margin"),
                ("B", "v3-fixed-depth-points"),
            }:
                raise ValueError("Incomparable teacher scale.")
            status, vals = examples(core, row)
            meta = {
                k: row[k]
                for k in (
                    "index",
                    "game_id",
                    "terrain_id",
                    "opening_id",
                    "split",
                    "rule",
                    "family",
                    "stage",
                    "quality",
                    "scale",
                    "depth",
                    "seed",
                )
            }
            meta["ordinal"] = ordinal
            blob = None
            if vals is not None:
                data, meta["y"], meta["moves"] = vals
                blob = zlib.compress(data.tobytes(), level=1)
            db.execute(
                "INSERT OR IGNORE INTO roots VALUES(?,?,?,?)",
                (row["index"], status, json.dumps(meta), blob),
            )
            if ordinal % 20 == 0:
                save()
        if ordinal < prior:
            raise ValueError("Source ends before the saved feature checkpoint")
        save()
    print(db.execute("SELECT status, COUNT(*) FROM roots GROUP BY status").fetchall())


def partition(meta):
    if meta["split"] == "train":
        return "train"
    value = int.from_bytes(sha256(meta["game_id"].encode()).digest()[:4], "big")
    return "check" if value % 3 == 0 else "select"


def load_rows(cache, roots):
    groups = []
    db = connect(cache)
    db.execute("BEGIN")
    completed = db.execute("SELECT complete FROM recipe").fetchone()
    if not completed or completed[0] < roots:
        raise ValueError("Requested feature prefix is incomplete")
    for raw, blob in db.execute(
        "SELECT meta, features FROM roots WHERE status='ok' ORDER BY idx"
    ):
        row = json.loads(raw)
        if row["ordinal"] > roots or partition(row) == "check":
            continue
        row["x"] = np.frombuffer(zlib.decompress(blob), dtype=np.float32).reshape(
            -1, 2, WIDTH
        )
        row["y"] = np.array(row["y"])
        row["partition"] = partition(row)
        groups.append(row)
    db.close()
    return groups


def train(rows, name, *, shrink=True):
    head = 0 if name == "child" else 1
    # Count independent games in which each motif occurs. Use no tuning data here.
    support = Counter()
    for row in rows:
        x = row["x"][:, head, 1:]
        support.update(np.flatnonzero(np.any(x != 0, axis=0)))
    keys = list(range(8))
    if name == "pv-lines":
        keys += sorted(
            (i for i in support if i >= 8 and support[i] >= 8),
            key=lambda i: (-support[i], i),
        )[:64]
    vectors, baseline, targets, importance, numeric = [], [], [], [], []
    for row in rows:
        y = row["y"]
        x = row["x"][:, head, :]
        pairs = [
            (i, j) if y[i] > y[j] else (j, i)
            for i, j in combinations(range(len(y)), 2)
            if y[i] != y[j]
        ]
        if len(pairs) > 24:
            pairs = Random(row["seed"]).sample(pairs, 24)
        if not pairs:
            continue
        a, b = np.array(pairs).T
        vectors.append((x[a, 1:] - x[b, 1:])[:, keys])
        baseline.extend((x[a, 0] - x[b, 0]) / 128)
        targets.extend(
            (y[a] - y[b]) / 128 if row["quality"] == "B" else np.zeros(len(pairs))
        )
        importance.extend(
            [(1 if row["quality"] == "A" else 0.5) / len(pairs)] * len(pairs)
        )
        numeric.extend([row["quality"] == "B"] * len(pairs))
    X = np.vstack(vectors).astype(float)
    base, margin, wt, B = map(np.asarray, (baseline, targets, importance, numeric))
    wt /= wt.sum()
    scale = np.maximum(0.025, np.sqrt(np.average(X * X, axis=0, weights=wt)))
    X /= scale
    w = np.zeros(len(keys))
    for _ in range(160):
        z = base + X @ w
        # Strict order for A and B. Only deep v3 estimates are in v3-point units.
        gradient = -1 / (1 + np.exp(np.clip(z, -40, 40))) + 0.4 * B * np.clip(
            z - margin, -1, 1
        )
        w -= 0.12 * (X.T @ (wt * gradient) + 0.15 * w)
    result = np.zeros(WIDTH - 1)
    result[keys] = np.clip(w * 128 / scale, -8192, 8192)
    if shrink:
        for k in keys[8:]:
            result[k] *= support[k] / (4 + support[k])
    return result


def add_choice(totals, row, scores):
    y = np.asarray(row["y"])
    # Match deterministic row-major tie breaking, independent of baseline's root order.
    chosen = max(
        range(len(y)),
        key=lambda i: (scores[i], -row["moves"][i][1], -row["moves"][i][0]),
    )
    loss = int(y.max() - y[chosen])
    t = totals.setdefault(
        row["quality"],
        dict(n=0, loss=0, optimal=0, scaled=0.0, missed=0, ordered=0, pairs=0),
    )
    t["n"] += 1
    t["loss"] += loss
    t["scaled"] += loss / max(1, int(np.ptp(y)))
    t["optimal"] += int(loss == 0)
    t["missed"] += int(row["quality"] == "A" and y.max() > 0 >= y[chosen])
    for i, j in combinations(range(len(y)), 2):
        if y[i] != y[j]:
            t["ordered"] += int((y[i] - y[j]) * (scores[i] - scores[j]) > 0)
            t["pairs"] += 1


def measure(rows, weights, mix, head):
    totals = {}
    for row in rows:
        x = row["x"][:, head, :]
        w = mix * weights.copy()
        w[8:] = np.rint(16 * w[8:]) / 16
        scores = np.rint(x[:, 0] + np.clip(x[:, 1:] @ w, -384, 384)).clip(-8191, 8191)
        add_choice(totals, row, scores)
    for t in totals.values():
        t["scaled"] /= t["n"]
    return totals


def fit(args):
    rows = load_rows(args.cache, args.roots)
    db = connect(args.cache)
    baseline, complete, digest = db.execute(
        "SELECT baseline,complete,digest FROM recipe"
    ).fetchone()
    db.close()
    signature = sha256(
        json.dumps(
            [(r["game_id"], r["quality"], r["y"].tolist()) for r in rows],
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    dependencies = {
        "baseline": baseline,
        "usable_root_sha256": signature,
        "source_sha256": digest if args.roots == complete else None,
        "script": sha256(Path(__file__).read_bytes()).hexdigest(),
    }
    checkpoint = args.output.with_suffix(".fit-checkpoint.json")
    if checkpoint.exists():
        saved = json.loads(checkpoint.read_bytes())
        if saved["dependencies"] != dependencies:
            raise ValueError("Training checkpoint belongs to another dataset or recipe")
    else:
        saved = {"dependencies": dependencies, "fits": {}}
    result = {
        "recipe": 1,
        "source_root_cap": args.roots,
        "dependencies": dependencies,
        "rules": {},
    }
    for rule in ("most", "least"):
        sub = [r for r in rows if r["rule"] == rule]
        tr = [r for r in sub if r["partition"] == "train"]
        tune = [r for r in sub if r["partition"] == "select"]
        if not tr or not tune:
            raise ValueError("Both teacher partitions required.")
        tr.sort(key=lambda r: sha256(("d1-curve|" + r["game_id"]).encode()).hexdigest())
        zero = np.zeros(WIDTH - 1)
        baseline = measure(tune, zero, 0, 1)
        reports, models = {}, {}
        for fraction in (0.125, 0.25, 0.5, 1.0):
            prefix = tr[: max(1, round(len(tr) * fraction))]
            for form in FORMS:
                checkpoint_key = f"{rule}/{fraction}/{form}"
                if checkpoint_key in saved["fits"]:
                    w = np.asarray(saved["fits"][checkpoint_key])
                else:
                    w = train(prefix, form)
                    saved["fits"][checkpoint_key] = w.tolist()
                    write_json(checkpoint, saved)
                # Select the whole corrected depth-two decision, also for child-trained weights.
                for mix in (0.25, 0.5, 1.0) if fraction == 1 else (0.5,):
                    k = f"{form}@{mix}/{fraction}"
                    score = measure(tune, w, mix, 1)
                    reports[k] = {
                        "games": len({r["game_id"] for r in prefix}),
                        "values": score,
                    }
                    models[k] = {
                        "weights": {
                            str(KEYS[i]): round(float(v * mix), 8)
                            for i, v in enumerate(w)
                            if v
                        },
                        "form": form,
                        "mix": mix,
                    }

        def key(k):
            s = reports[k]["values"]
            return (
                sum(s[q]["scaled"] for q in s) / len(s),
                len(models[k]["weights"]),
                k,
            )

        full = [k for k in models if k.endswith("/1.0")]
        allowed = [
            k
            for k in full
            if all(
                reports[k]["values"][q]["scaled"] <= baseline[q]["scaled"] + 0.025
                and reports[k]["values"][q]["missed"] <= baseline[q]["missed"]
                for q in baseline
            )
        ]
        challenger = min(allowed or full, key=key)
        improvement = sum(
            baseline[q]["scaled"] - reports[challenger]["values"][q]["scaled"]
            for q in baseline
        ) / len(baseline)
        result["rules"][rule] = {
            "candidate": challenger,
            "improvement": improvement,
            "eligible": bool(allowed) and improvement >= 0.015 and len(baseline) == 2,
            "train_games": len(tr),
            "tuning_games": len(tune),
            "baseline": baseline,
            "model": models[challenger],
            "reports": reports,
            "models": models,
            "line_alternative": models[
                min((k for k in full if k.startswith("pv-lines@")), key=key)
            ],
        }
        # These are controls, never eligible for model selection. Keep lambda
        # fixed to distinguish teacher quality and shrinkage from scale tuning.
        controls = {}
        for quality in ("A", "B"):
            subset = [r for r in tr if r["quality"] == quality]
            if subset:
                controls["pv-" + quality] = {
                    "games": len(subset),
                    "values": measure(tune, train(subset, "pv"), 0.5, 1),
                }
        line_weights = train(tr, "pv-lines", shrink=False)
        controls["lines-no-shrink"] = {
            "games": len(tr),
            "values": measure(tune, line_weights, 0.5, 1),
        }
        support = np.zeros(len(CODES), dtype=int)
        for row in tr:
            support += np.any(row["x"][:, 1, 9:] != 0, axis=0)
        coverage = Counter()
        for row in tune:
            present = np.any(row["x"][:, 1, 9:] != 0, axis=0)
            coverage["signed_motif_roots"] += int(np.sum(present))
            coverage["below_eight_training_games"] += int(
                np.sum(present & (support < 8))
            )
            coverage["outside_fitted_keys"] += int(
                np.sum(present & (line_weights[8:] == 0))
            )
        result["rules"][rule]["ablations"] = controls
        result["rules"][rule]["line_coverage"] = coverage
        print(rule, challenger, improvement, baseline, flush=True)
    write_json(args.output, result)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("prepare", "fit"))
    p.add_argument("--base", type=Path)
    p.add_argument("--data", type=Path)
    p.add_argument("--cache", required=True, type=Path)
    p.add_argument("--output", type=Path)
    p.add_argument("--roots", default=1000, type=int)
    p.add_argument("--seconds", default=300, type=int)
    p.add_argument("--follow", action="store_true")
    args = p.parse_args()
    (prepare if args.action == "prepare" else fit)(args)


if __name__ == "__main__":
    main()
