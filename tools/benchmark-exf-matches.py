"""Paired product-budget matches between isolated Python runtimes and their own EX cores."""
import argparse
from contextlib import ExitStack, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
from random import Random
from select import select
from subprocess import Popen, PIPE, check_output
import sys

from reversi_ex.domain import Cell, apply_move, initial_position, legal_moves, resolve_turn
from reversi_ex.storage.legacy_board import serialize_legacy_board
from exrr_cohort import canonical_rows, final_openings

ROOT = Path(__file__).resolve().parents[1]


def openings(seed=2026112611):
    fixtures = ROOT / "tests/fixtures/exai"
    prior = final_openings(fixtures)
    for split in ("tuning", "holdout", "reserve"):
        prior.extend(json.loads((fixtures / f"{split}.json").read_text()))
    seen = {canonical_rows(item["rows"]) for item in prior if item["victory"] == "most"}
    for index in range(8):
        rng = Random(f"EXF-product|{seed}|{index}")
        while True:
            position = initial_position()
            for _ in range(12 + index):
                turn = resolve_turn(position)
                if turn.result:
                    break
                position = apply_move(turn.position, rng.choice(legal_moves(turn.position)).coordinate)[0]
            orbit = canonical_rows(serialize_legacy_board(position).splitlines())
            if not resolve_turn(position).result and orbit not in seen:
                break
        seen.add(orbit)
        yield position


def identity(directory, core):
    return {"source": check_output(["git", "-C", directory, "rev-parse", "HEAD"], text=True).strip(),
            "core": sha256(core.read_bytes()).hexdigest()}


@contextmanager
def host(directory, core, script):
    env = dict(os.environ, PYTHONPATH=str(directory / "src"), REVERSI_EX_NATIVE_CORE=str(core))
    child = Popen([sys.executable, str(script), "--host"], cwd=directory, env=env,
                  stdin=PIPE, stdout=PIPE, text=True, bufsize=1)
    try:
        yield child
    finally:
        child.stdin.close()
        try:
            child.wait(timeout=10)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
            child.stdout.close()


def play(root, hosts, new_color, levels, owner):
    position = root
    stats = {side: {"requests": 0, "over": 0, "peak_ms": 0, "fallback": 0,
                    "backend_switch": 0, "deadline": 0} for side in hosts}
    while True:
        turn = resolve_turn(position)
        if turn.result:
            return dict(score=.5 if turn.result.winner is None else int(turn.result.winner is new_color),
                        black=turn.result.counts.black, white=turn.result.counts.white, stats=stats)
        position = turn.position
        side = "new" if position.side_to_move is new_color else "old"
        player = hosts[side]
        payload = {"board": serialize_legacy_board(position), "side": int(position.side_to_move),
                   "rule": position.victory.value, "level": levels[side], "owner": owner}
        player.stdin.write(json.dumps(payload) + "\n")
        player.stdin.flush()
        if not select([player.stdout], [], [], 16)[0]:
            return dict(score=None, error=f"{side}:supervisor_timeout", stats=stats)
        line = player.stdout.readline()
        if not line:
            return dict(score=None, error=f"{side}:worker_exit", stats=stats)
        r = json.loads(line)
        s = stats[side]
        s["requests"] += 1
        s["over"] += r["over"]
        s["peak_ms"] = max(s["peak_ms"], round(max(0, r["ms"] - r["budget"]), 3))
        s["fallback"] += r["source"] == "fallback"
        s["backend_switch"] += r["backend"] == "ex-python-fallback"
        s["deadline"] += r["status"] == "timeout"
        if r["move"] is None or tuple(r["move"]) not in {m.coordinate for m in legal_moves(position)}:
            return dict(score=None, error=f"{side}:{r['status']}:{r['error']}", stats=stats)
        position = apply_move(position, tuple(r["move"]))[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", required=True, type=Path)
    parser.add_argument("--baseline-core", required=True, type=Path)
    parser.add_argument("--candidate", default=ROOT, type=Path)
    parser.add_argument("--candidate-core", required=True, type=Path)
    parser.add_argument("--level", choices=("very_hard", "master"), required=True)
    parser.add_argument("--seed", type=int, default=2026112611, help="Domain-separated opening series")
    parser.add_argument("--opponent-level", choices=("hard", "very_hard", "master"))
    parser.add_argument("--indices", nargs="+", type=int, choices=range(8), required=True)
    parser.add_argument("--checkpoint", type=Path, required=True)
    options = parser.parse_args()
    cores = {"old": (options.baseline.resolve(), options.baseline_core.resolve()),
             "new": (options.candidate.resolve(), options.candidate_core.resolve())}
    sources = {k: identity(directory, core) for k, (directory, core) in cores.items()}
    plan = {"engines": sources, "level": options.level, "seed": f"EXF-product|{options.seed}"}
    levels = {"new": options.level, "old": options.opponent_level or options.level}
    if options.opponent_level:
        plan["opponent_level"] = options.opponent_level
    rows = {}
    if options.checkpoint.exists():
        previous = json.loads(options.checkpoint.read_text())
        if previous["plan"] != plan:
            raise ValueError("Checkpoint refers to a different pair of builds.")
        rows = previous["games"]
    cases = tuple(openings(options.seed))
    for i in options.indices:
        for color in (Cell.BLACK, Cell.WHITE):
            key = f"{i}:{color.name}"
            if key in rows:
                continue
            # A fresh pair of hosts per game excludes move hints and failures from preceding games.
            with ExitStack() as stack:
                hosts = {k: stack.enter_context(host(d, c, ROOT / "tools/benchmark-exf-runtime.py"))
                         for k, (d, c) in cores.items()}
                rows[key] = dict(position=cases[i].position_hash, **play(cases[i], hosts, color, levels, key))
            temporary = options.checkpoint.with_suffix(".tmp")
            temporary.write_text(json.dumps({"plan": plan, "games": rows}, sort_keys=True))
            temporary.replace(options.checkpoint)
            print(key, flush=True)


if __name__ == "__main__":
    main()
