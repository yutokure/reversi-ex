"""Generate D1 independent, ranked all-move roots. Root mover maximizes every teacher target."""

import argparse
from collections import Counter
from dataclasses import replace
from hashlib import sha256
import json
import sqlite3
from pathlib import Path
from random import Random
from runpy import run_path
from time import monotonic

from reversi_ex.ai.bitboard import BitBoard, bit_indices
from reversi_ex.ai.ex_core import NativeExCore
from reversi_ex.domain import (
    BoardTopology,
    Cell,
    Mode,
    Position,
    Victory,
    apply_move,
    initial_position,
    opponent,
)
from reversi_ex.generation.dungeon import DungeonGenerationError
from exrr_cohort import canonical_rows, final_openings

TOOLS = Path(__file__).resolve().parent
OLD = run_path(str(TOOLS / "train-ex-pattern.py"))
FAMILIES = (
    "standard",
    "odd",
    "irregular",
    "small",
    "corners",
    "standard",
    "sandbox",
    "pass",
    "standard",
    "odd",
    "small",
    "irregular",
    "sparse64",
    "river",
    "dense64",
    "dungeon",
)
SPLITS = ("train", "tune", "test")
SEED = 781352679


def digest(value):
    return sha256(value).hexdigest()


def json_line(record):
    return json.dumps(record, separators=(",", ":"), sort_keys=True, allow_nan=False) + "\n"


def orbit(rows, turn):
    # Ignore victory to catch the same underlying position with the opposite rule.
    if turn == Cell.WHITE:
        rows = [row.translate(str.maketrans("BW", "WB")) for row in rows]
    return digest("\n".join(canonical_rows(rows)).encode())


def rows_for(p):
    flat = bytes(35 if w else b".BW"[s] for w, s in zip(p.topology.wall_mask, p.stones)).decode("ascii")
    return [flat[i : i + p.topology.width] for i in range(0, len(flat), p.topology.width)]


def schedule(index):
    block, slot = divmod(index, len(FAMILIES))
    family = FAMILIES[slot]
    rng = Random(f"exf-d1|{SEED}|{index}")
    seed = rng.getrandbits(63)
    split = rng.choices(SPLITS, weights=(8, 1, 1))[0]
    rule = (Victory.MOST, Victory.LEAST)[(block + slot) % 2]
    stage = ("early", "mid", "late")[(block // 2 + slot) % 3]
    return family, split, seed, rule, stage


def create(family, split, seed, rng, rule, deadline):
    tier = SPLITS.index(split)
    if family in ("small", "pass", "odd", "corners", "sandbox"):
        dims = {
            "small": ((4, 5), (5, 5), (5, 6)),
            "pass": ((5, 6), (4, 5), (4, 6)),
            "odd": ((7, 9), (7, 11), (9, 11)),
            "corners": ((8, 8), (8, 9), (7, 8)),
            "sandbox": ((7, 8), (8, 9), (9, 9)),
        }
        w, h = dims[family][tier]
        if family == "corners":
            return initial_position(Mode.CORNER_WALLS, w, h, victory=rule)
        if family in ("small", "pass"):
            # Partition wall patterns as well as seeds for small exact examples.
            walls = bytearray(w * h)
            for i in rng.sample([i for i in range(w * h) if i // w in (0, h - 1)], 1 + rng.randrange(4)):
                walls[i] = 1
            return OLD["opening"](w, h, bytes(walls), w // 2 - 1, h // 2 - 1, rule)
        if family == "odd":
            return initial_position(Mode.NORMAL, w, h, victory=rule)
        walls = bytes(rng.random() < 0.12 for _ in range(w * h))
        stones = bytes(0 if wall else rng.choices((0, 1, 2), weights=(6, 2, 2))[0] for wall in walls)
        return Position(BoardTopology(w, h, walls), stones, victory=rule)
    if family == "river":
        # The product River preset supports majority. Its floor also admits a sandbox minority rule.
        return replace(initial_position(Mode.RIVER64), victory=rule)
    if family == "dense64":
        walls = bytearray(4096)
        for i in rng.sample(range(4096), 8):
            walls[i] = 1
        stones = bytearray(0 if w else rng.randint(1, 2) for w in walls)
        for i in rng.sample([i for i, v in enumerate(stones) if v], rng.randrange(11, 16)):
            stones[i] = 0
        return Position(BoardTopology(64, 64, bytes(walls)), bytes(stones), victory=rule)
    return OLD["start_position"](family, rule, rng, seed & 0xFFFFFFFF, deadline)


def advance(board, stones, side, i):
    bit = 1 << i
    flips = board.flips(side, bit)
    if not flips:
        raise ValueError("Illegal PV move")
    board.make(side, bit, flips)
    for j in bit_indices(flips | bit):
        stones[j] = int(side)


def trajectory(start, family, stage, rng, deadline):
    board, stones, side = BitBoard(start), bytearray(start.stones), start.side_to_move
    empty = (
        board.empty & board.active_area(board.legal(side) | board.legal(opponent(side)))
    ).bit_count()
    if family in ("pass", "small"):
        target = max(0, empty - rng.randint(3, 5))
    elif family == "dense64":
        target = 0
    elif family in ("river", "sparse64"):
        target = rng.randint(10, 17) if stage == "early" else rng.randint(18, 35)
    else:
        target = {
            "early": rng.randint(8, 12),
            "mid": int(empty * rng.uniform(0.35, 0.57)),
            "late": max(5, empty - rng.randint(10, 17)),
        }[stage]
    opening = None
    for ply in range(empty + 1):
        OLD["check_deadline"](deadline)
        moves = board.legal(side)
        passed = not moves
        if passed:
            side = opponent(side)
            moves = board.legal(side)
        if not moves:
            return None
        if ply == min(10, target):
            p = replace(start, stones=bytes(stones), side_to_move=side)
            opening = orbit(rows_for(p), side)
        if ply >= target and moves.bit_count() >= 2 and (family != "pass" or passed):
            root = replace(start, stones=bytes(stones), side_to_move=side)
            return root, passed, opening, ply, empty - ply
        i = rng.choice(list(bit_indices(moves)))
        advance(board, stones, side, i)
        side = opponent(side)
    return None


def line_state(root, line):
    board, stones, side = BitBoard(root), bytearray(root.stones), root.side_to_move
    pass_after = False
    child_orbit = None
    for j, move in enumerate(line.pv):
        advance(board, stones, side, root.topology.index_at(move))
        side = opponent(side)
        if not board.legal(side):
            if board.legal(opponent(side)):
                side = opponent(side)
                if j == 0:
                    pass_after = True
            elif j + 1 != len(line.pv):
                raise ValueError("PV continues beyond terminal")
            else:
                side = None
        if j == 0:
            p = replace(root, stones=bytes(stones), side_to_move=side or opponent(root.side_to_move))
            child_orbit = orbit(rows_for(p), p.side_to_move)
    p = replace(root, stones=bytes(stones), side_to_move=side or root.side_to_move)
    return side, pass_after, child_orbit, orbit(rows_for(p), p.side_to_move)


def labels(core, root, exact, depth, deadline):
    snaps = []
    before = monotonic()
    status = core.search_midgame(
        root,
        deadline=deadline,
        depth_limit=depth,
        all_candidates=True,
        fixed=True,
        on_snapshot=lambda _, s: snaps.append(s),
    )
    elapsed = (monotonic() - before) * 1000
    if status != "complete" or not snaps:
        return "teacher_" + status, None
    snap = snaps[-1]
    moves = set(bit_indices(BitBoard(root).legal(root.side_to_move)))
    if snap.selective or {root.topology.index_at(c.move) for c in snap.candidates} != moves:
        raise ValueError("Incomplete or selective teacher traversal")
    if not exact and (snap.depth != depth or any(c.terminal or c.solved for c in snap.candidates)):
        return "mixed_or_solved", None
    if exact and not all(c.solved and c.terminal and c.pv_complete for c in snap.candidates):
        return "unproved", None
    cands = []
    ids = set()
    for line in snap.candidates:
        leaf, passed, child_id, leaf_id = line_state(root, line)
        ids.update((child_id, leaf_id))
        score = line.utility
        if exact:
            score -= 8192 if score > 0 else -8192 if score < 0 else 0
            oracle = -OLD["exact_utility"](apply_move(root, line.move)[0], deadline)
            if oracle != score or leaf is not None:
                raise ValueError(("Independent oracle differs", line.move, oracle, score))
        cands.append(
            dict(
                move=line.move,
                teacher_score=score,
                pv=line.pv,
                pv_complete=line.pv_complete,
                pv_depth_complete=(leaf is None or len(line.pv) == depth),
                leaf_turn=leaf.name if leaf else None,
                pass_after=passed,
            )
        )
    scores = [c["teacher_score"] for c in cands]
    for c in cands:
        c.update(
            rank=1 + sum(s > c["teacher_score"] for s in scores), loss=max(scores) - c["teacher_score"]
        )
    return "complete", (
        dict(
            candidates=cands,
            elapsed_ms=round(elapsed, 3),
            nodes=snap.nodes,
            depth=snap.depth,
            quality="A" if exact else "B",
            scale="rule-disc-margin" if exact else "v3-fixed-depth-points",
        ),
        ids,
    )


def protected():
    groups = []
    fixtures = TOOLS.parent / "tests/fixtures/exai"
    for path in fixtures.glob("*.json"):
        items = json.loads(path.read_bytes())
        groups.extend(items if isinstance(items, list) else [items])
    groups.extend(final_openings(fixtures))
    return {orbit(r["rows"], Cell[r["turn"].upper()]) for r in groups}


def records(path):
    if not path.exists():
        return
    with path.open("rb+") as stream:
        while raw := stream.readline():
            if not raw.endswith(b"\n"):
                stream.truncate(stream.tell() - len(raw))
                return
            yield json.loads(raw)


def collect(args):
    args.out.mkdir(parents=True, exist_ok=True)
    excluded = protected()
    plan = dict(
        recipe=digest(Path(__file__).read_bytes()),
        core=digest(args.core.read_bytes()),
        seed=SEED,
        fixtures=digest("\n".join(sorted(excluded)).encode()),
        target_depth=6,
        per_root_seconds=args.per_root_seconds,
        roots_limit=12000,
        max_attempts=36000,
    )
    replay = json.loads(args.replay_manifest.read_bytes()) if args.replay_manifest else None
    mask = bytes.fromhex(replay["accepted_index_mask_lsb"]) if replay else None
    if replay:
        if sum(x.bit_count() for x in mask) != replay["roots"]:
            raise ValueError("Replay manifest count disagrees with its index mask.")
        plan["reference_core"] = replay["native_sha256"]
        if plan["reference_core"] != plan["core"]:
            print(
                "Replaying with a different binary. The full run will check the recorded label digest."
            )
        plan["replay"] = digest(args.replay_manifest.read_bytes())
    plan_path = args.out / "plan.json"
    if plan_path.exists() and json.loads(plan_path.read_bytes()) != plan:
        raise ValueError("Incompatible plan or engine")
    if not plan_path.exists():
        pending = plan_path.with_suffix(".tmp")
        pending.write_text(json_line(plan))
        pending.replace(plan_path)
    owners = {}
    roots = set()
    done = set()
    rejected = Counter()
    accepted = 0
    for row in records(args.out / "roots.jsonl"):
        if row["index"] in done or row["orbit"] in roots or not row["candidates"]:
            raise ValueError("Duplicate index or root in checkpoint")
        done.add(row["index"])
        roots.add(row["orbit"])
        for key in row["partition_keys"]:
            if key in excluded or owners.setdefault(key, row["split"]) != row["split"]:
                raise ValueError("Partition overlap in checkpoint")
        accepted += 1
    for row in records(args.out / "rejects.jsonl"):
        if row["index"] in done:
            raise ValueError("Duplicate index in rejection ledger")
        done.add(row["index"])
        rejected[row["status"]] += 1
    core = NativeExCore(args.core)
    deadline = monotonic() + args.seconds
    with (
        (args.out / "roots.jsonl").open("a", buffering=1) as good,
        (args.out / "rejects.jsonl").open("a", buffering=1) as bad,
    ):
        for index in range(plan["max_attempts"]):
            if accepted >= args.roots or monotonic() >= deadline:
                break
            if mask is not None and (
                index // 8 >= len(mask) or not mask[index // 8] & (1 << (index % 8))
            ):
                continue
            if index in done:
                continue
            family, split, seed, rule, stage = schedule(index)
            rng = Random(seed)
            local = min(deadline, monotonic() + args.per_root_seconds)
            try:
                start = create(family, split, seed, rng, rule, local)
                terrain = digest(
                    "\n".join(
                        canonical_rows([r.translate(str.maketrans("BW", "..")) for r in rows_for(start)])
                    ).encode()
                )
                boundary = set() if family == "standard" else {"terrain-" + terrain}
                if any(owners.get(k, split) != split for k in boundary):
                    status = "shared_terrain"
                else:
                    sample = trajectory(start, family, stage, rng, local)
                    status = "no_multi_move_root"
                    if sample:
                        root, passed, opening, ply, empty = sample
                        rows = rows_for(root)
                        ident = orbit(rows, root.side_to_move)
                        boundary.update((opening, ident))
                        status = "duplicate_or_overlap"
                        if (
                            ident not in roots
                            and not boundary & excluded
                            and all(owners.get(k, split) == split for k in boundary)
                        ):
                            exact = family in ("pass", "small")
                            status, result = labels(
                                core, root, exact, max(1, empty) if exact else 6, local
                            )
                            if result:
                                metadata, downstream = result
                                boundary.update(downstream)
                                if boundary & excluded or any(
                                    owners.get(k, split) != split for k in boundary
                                ):
                                    status = "child_or_leaf_overlap"
                                else:
                                    for key in boundary:
                                        owners[key] = split
                                    roots.add(ident)
                                    occupancy = root.stones.count(1) + root.stones.count(2)
                                    phase = occupancy / (empty + occupancy)
                                    row = dict(
                                        index=index,
                                        game_id=f"d1-{index}",
                                        seed=seed,
                                        split=split,
                                        family=family,
                                        stage="early"
                                        if phase < 0.35
                                        else "mid"
                                        if phase < 0.72
                                        else "late",
                                        rule=rule.value,
                                        root=rows,
                                        turn=root.side_to_move.name,
                                        pass_before=passed,
                                        ply=ply,
                                        active_empty=empty,
                                        orbit=ident,
                                        opening_id=opening,
                                        terrain_id=terrain,
                                        partition_keys=sorted(boundary),
                                        **metadata,
                                    )
                                    good.write(json_line(row))
                                    accepted += 1
                                    if accepted % 100 == 0:
                                        print(f"{accepted} roots at {index + 1} attempts", flush=True)
                                    continue
            except (TimeoutError, DungeonGenerationError) as error:
                if monotonic() >= deadline:
                    break
                status = type(error).__name__
            if monotonic() >= deadline:
                break
            if replay:
                raise RuntimeError(
                    f"Replay index {index} returned {status}. Resume with the same checkpoint."
                )
            rejected[status] += 1
            bad.write(json_line(dict(index=index, seed=seed, status=status)))
    if replay and accepted == replay["roots"]:
        fingerprint = sha256()
        for row in records(args.out / "roots.jsonl"):
            row.pop("elapsed_ms")
            fingerprint.update(json_line(row).encode())
        if fingerprint.hexdigest() != replay["labels_sha256"]:
            raise ValueError("Replayed labels do not match their frozen digest.")
    print(json_line(dict(roots=accepted, rejected=rejected)), end="")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--roots", type=int, default=10000)
    parser.add_argument("--seconds", type=float, default=3600)
    parser.add_argument("--per-root-seconds", type=float, default=2)
    parser.add_argument(
        "--replay-manifest", type=Path, help="Regenerate just the published independent games."
    )
    options = parser.parse_args()
    if (
        not 1 <= options.roots <= 12000
        or not 0 < options.seconds <= 3600
        or not 0 < options.per_root_seconds <= 60
    ):
        parser.error("Use positive limits within the 12,000-root/one-hour research ceiling.")
    options.out.mkdir(parents=True, exist_ok=True)
    # SQLite releases this writer lock even if an interrupted teacher process dies.
    with sqlite3.connect(options.out / "writer.sqlite3", timeout=0) as writer:
        writer.execute("BEGIN EXCLUSIVE")
        collect(options)
