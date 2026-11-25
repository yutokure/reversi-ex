"""Reproduce the independent wide-root estimates and paired games. Output checkpointed JSONL."""
import argparse
import ctypes as ct
from hashlib import sha256
import json
from pathlib import Path
from random import Random
from time import monotonic, process_time

from reversi_ex.ai.ex_core import NativeExCore
from reversi_ex.domain import Cell, Position, Victory, apply_move, resolve_turn
from reversi_ex.domain.rules import move_at
from reversi_ex.storage.legacy_board import parse_legacy_board


class Frame(ct.Structure):
    _fields_ = [(name, ct.c_int32) for name in
                "depth covered legal square utility full_depth full_square width revived recovered unstable deferred".split()]
    _fields_ += [("nodes", ct.c_uint64), ("mask", ct.c_uint64 * 64)]


Callback = ct.CFUNCTYPE(None, ct.POINTER(Frame), ct.c_void_p)
POLICIES = ("full", "fixed8", "race", "revival", "timed")


def fixture_cases():
    path = Path(__file__).resolve().parents[1] / "tests/fixtures/exai/tuning.json"
    for row in json.loads(path.read_text()):
        if row["stage"] == "mid":
            yield row["id"], parse_legacy_board("\n".join(row["rows"]), victory=Victory(row["victory"]),
                                              side_to_move=Cell[row["turn"].upper()])


def cases(group, core):
    if group == "fixtures":
        yield from fixture_cases()
        return
    if group in ("examples", "guards"):
        indices = (28, 39, 71) if group == "examples" else (251, 458)
        for index in indices:
            rng = Random((2026112580 if group == "examples" else 2026113000) + index)
            yield str(index), Position.from_rows([rng.choices(list(Cell), (7, 7, 7, 1), k=24) for _ in range(16)],
                                                 victory=Victory.LEAST if group == "examples" and index % 2 else Victory.MOST)
        return
    seed = {"development": 2026112700, "check": 2026112800, "games": 2026112900}[group]
    # Each family/rule has its own seed stream. Only legal count determines inclusion.
    for index in range(8 if group == "games" else 16):
        family = index // 2 % 4
        width, height, walls = [(24, 16, 1), (25, 17, 2), (31, 14, 1), (24, 19, 0)][family]
        rule = Victory.LEAST if index % 2 else Victory.MOST
        rng = Random(seed * 100 + index)
        for trial in range(1000):
            rows = [rng.choices(list(Cell), (7, 7, 7, walls), k=width) for _ in range(height)]
            if family == 2:
                for y in range(2, height - 2):
                    if y % 4:
                        rows[y][width // 2] = Cell.WALL
            pos = Position.from_rows(rows, victory=rule)
            if core.legal_bits(pos).bit_count() >= 80:
                yield f"{group}-{index}-{trial}", pos
                break
        else:
            raise RuntimeError("Insufficient broad roots in seed stream")


def teacher(core, pos, depth, budget, best_budget=0):
    frames = []
    start = monotonic()
    status = core.search_midgame(pos, deadline=start + budget / 1000, depth_limit=depth, fixed=True,
                                 all_candidates=True, on_snapshot=lambda _, f: frames.append(f))
    values = {}
    if frames and frames[-1].depth == depth:
        values = {pos.topology.index_at(c.move): c.utility for c in frames[-1].candidates}
        assert len(values) == core.legal_bits(pos).bit_count()
    label = dict(teacher_depth=depth, teacher_status=status, teacher_ms=(monotonic() - start) * 1000, values=values)
    if not values and best_budget:
        start = monotonic()
        frames.clear()
        label["best_status"] = core.search_midgame(pos, deadline=start + best_budget / 1000, depth_limit=depth,
                                                   fixed=True, all_candidates=False,
                                                   on_snapshot=lambda _, f: frames.append(f))
        label["best_ms"] = (monotonic() - start) * 1000
        if frames and frames[-1].depth == depth:
            label["best_utility"] = frames[-1].utility
            label["best_square"] = pos.topology.index_at(frames[-1].candidates[0].move)
    return label


def make_runner(path):
    run = ct.CDLL(str(path)).exf_wide_move
    run.argtypes = [ct.c_int, ct.c_int, ct.c_char_p, ct.c_char_p, ct.c_int, ct.c_int, ct.c_int,
                    ct.c_int, ct.c_uint64, Callback, ct.c_void_p]
    run.restype = ct.c_int
    return run


def choose(run, pos, policy, depth, budget):
    start, cpu = monotonic(), process_time()
    deadline = start + budget / 1000
    frames = []

    @Callback
    def snapshot(ptr, _unused):
        if monotonic() <= deadline:
            frames.append(Frame.from_buffer_copy(ptr.contents))

    board = NativeExCore._board(pos, None)
    remaining = int((deadline - monotonic()) * 1_000_000)
    status = run(*board, pos.victory is Victory.LEAST, depth, policy, remaining, snapshot, None) if remaining > 0 else 1
    result = dict(status=status, ms=(monotonic() - start) * 1000, cpu_ms=(process_time() - cpu) * 1000)
    if not frames:
        result["response_ms"] = (monotonic() - start) * 1000
        return result
    final = frames[-1]
    result.update({name: getattr(final, name) for name, _ in Frame._fields_ if name != "mask"})
    if final.covered < final.legal:
        result["covered_mask"] = hex(sum(int(word) << (i * 64) for i, word in enumerate(final.mask)))
    if final.square >= 0:
        move = pos.topology.coordinates(final.square)
        if move_at(pos.topology, pos.stones, move, pos.side_to_move) is None:
            turn = resolve_turn(pos)
            if turn.passed is None or move_at(pos.topology, pos.stones, move, turn.position.side_to_move) is None:
                raise AssertionError("The search selected an illegal move")
            result["passed"] = turn.passed.name
    result["response_ms"] = (monotonic() - start) * 1000
    return result


def score(data, label):
    values = label["values"]
    if "square" not in data:
        return {}
    if not values:
        if data["square"] == label.get("best_square"):
            return dict(rank=1, loss=0, retained=True, reference="full_best_move")
        if "best_utility" in label and data["depth"] == label["teacher_depth"]:
            loss = label["best_utility"] - data["utility"]
            assert loss >= 0
            return dict(loss=loss, retained=loss == 0, reference="full_best_and_common_depth")
        return {}
    value = values[data["square"]]
    best = max(values.values())
    mask = int(data.get("covered_mask", "0"), 16)
    if mask:
        scope = {square for square in values if mask >> square & 1}
        assert len(scope) == data["covered"] == mask.bit_count() and data["square"] in scope
    else:
        assert data["covered"] == len(values)
        scope = values.keys()
    if data["depth"] == label["teacher_depth"]:
        assert data["utility"] == value == max(values[square] for square in scope)
    retained = any(values[square] == best for square in scope)
    return dict(rank=1 + sum(v > value for v in values.values()), loss=best - value, retained=retained,
                reference="all_candidates")


def game(run, pos, candidate, black, budget):
    plies = eligible = timeouts = 0
    peak_ms = 0
    total_ms = cpu_ms = 0.0
    while True:
        turn = resolve_turn(pos)
        if turn.result is not None:
            winner = turn.result.winner
            return dict(winner=winner.name if winner else "DRAW", disc_black=turn.result.counts.black,
                        disc_white=turn.result.counts.white, plies=plies, eligible=eligible, timeouts=timeouts,
                        total_ms=total_ms, cpu_ms=cpu_ms, peak_ms=peak_ms)
        pos = turn.position
        policy = candidate if (pos.side_to_move is Cell.BLACK) == black else 0
        result = choose(run, pos, policy, 128, budget)
        timeouts += result["status"] == 1
        peak_ms = max(peak_ms, result["response_ms"])
        total_ms += result["response_ms"]
        cpu_ms += result["cpu_ms"]
        if result.get("square", -1) < 0:
            return dict(winner=None, plies=plies, stop=result, eligible=eligible, timeouts=timeouts)
        eligible += result["legal"] >= 80
        pos, _ = apply_move(pos, pos.topology.coordinates(result["square"]))
        plies += 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["screen", "game"])
    parser.add_argument("--lib", type=Path, required=True)
    parser.add_argument("--group", choices=["examples", "guards", "fixtures", "development", "check", "games"], required=True)
    parser.add_argument("--match", default="", help="Restrict case IDs by substring")
    parser.add_argument("--limit", type=int, default=0, help="First N matching deterministic cases")
    parser.add_argument("--output", type=Path, required=True, help="Resume identical configuration from completed rows")
    parser.add_argument("--teacher-cache", type=Path, help="Reuse completed labels with identical binary, root and depth")
    parser.add_argument("--offset", type=int, default=0, help="Rotate timing order for a repeat")
    parser.add_argument("--teacher-depth", type=int, default=4)
    parser.add_argument("--best-reference-ms", type=int, default=0, help="Separate full-width best-only teacher if all candidates time out")
    parser.add_argument("--teacher-ms", type=int, default=10000)
    parser.add_argument("--budget-ms", type=int, default=100)
    parser.add_argument("--depth", type=int, default=128)
    parser.add_argument("--game-policy", type=int, choices=(1, 2, 3, 4), default=3)
    args = parser.parse_args()
    path = args.lib.resolve()
    core, run = NativeExCore(path), make_runner(path)
    config = dict(binary=sha256(path.read_bytes()).hexdigest(), mode=args.mode, group=args.group,
                  budget=args.budget_ms, depth=args.depth, teacher_cap=args.teacher_ms, label_depth=args.teacher_depth, best_cap=args.best_reference_ms,
                  game_policy=args.game_policy, match=args.match, limit=args.limit, offset=args.offset)
    labels = {}
    if args.teacher_cache:
        for line in args.teacher_cache.read_text().splitlines():
            row = json.loads(line)
            if row["config"]["binary"] != config["binary"] or row["teacher_depth"] != args.teacher_depth:
                raise ValueError("Teacher library or depth differs")
            if row["values"]:
                labels[row["hash"]] = {key: row[key] for key in ("teacher_depth", "teacher_status", "teacher_ms")}
                labels[row["hash"]]["values"] = {int(sq): v for sq, v in row["values"].items()}
    done = set()
    if args.output.exists():
        for line in args.output.read_text().splitlines():
            row = json.loads(line)
            if row["config"] != config:
                raise ValueError("Checkpoint configuration differs")
            done.add((row["case"], row["arm"]))
    with args.output.open("a") as stream:
        selected = ((name, pos) for name, pos in cases(args.group, core) if args.match in name)
        for index, (name, pos) in enumerate(selected):
            if args.limit and index >= args.limit:
                break
            common = dict(case=name, hash=pos.position_hash, rule=pos.victory.value, size=list((pos.topology.width,
                          pos.topology.height)), walls=pos.topology.wall_mask.count(1),
                          empty=pos.stones.count(0) - pos.topology.wall_mask.count(1), config=config)
            if args.mode == "game":
                jobs = ["black", "white"] if (index + args.offset) % 2 == 0 else ["white", "black"]
            else:
                start = (index + args.offset) % len(POLICIES)
                jobs = list(POLICIES[start:] + POLICIES[:start])
            jobs = [arm for arm in jobs if (name, arm) not in done]
            if not jobs:
                continue
            if args.mode == "screen":
                label = labels.get(pos.position_hash) or teacher(core, pos, args.teacher_depth, args.teacher_ms, args.best_reference_ms)
            for arm in jobs:
                if args.mode == "game":
                    result = game(run, pos, args.game_policy, arm == "black", args.budget_ms)
                else:
                    data = choose(run, pos, POLICIES.index(arm), args.depth, args.budget_ms)
                    result = dict(**data, **score(data, label), **label)
                stream.write(json.dumps(dict(**common, arm=arm, **result)) + "\n")
                stream.flush()


if __name__ == "__main__":
    main()
