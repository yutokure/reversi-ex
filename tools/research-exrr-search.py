"""Alternate explicit EX builds on identical tuning positions; emit one JSONL checkpoint per request."""

import argparse
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
from time import monotonic, process_time

from reversi_ex.ai.ex_core import NativeExCore
from reversi_ex.domain import Cell, Victory, apply_move, resolve_turn
from reversi_ex.storage.legacy_board import parse_legacy_board


def game(position, core, black, white, budget_ms):
    moves = []
    timed_out = 0
    peak_overrun_ms = 0.0
    for _ in range(len(position.stones) + 1):
        turn = resolve_turn(position)
        if turn.result is not None:
            winner = turn.result.winner
            return dict(winner=winner.name if winner is not None else "DRAW", moves=moves, timeouts=timed_out,
                        peak_overrun_ms=round(peak_overrun_ms, 3))
        position = turn.position
        policy = black if position.side_to_move is Cell.BLACK else white
        frames = []
        start = monotonic()
        status = core.search_midgame(position, deadline=start + budget_ms / 1000, depth_limit=128,
                                    all_candidates=False, policy=policy,
                                    on_snapshot=lambda _, snapshot: frames.append(snapshot))
        elapsed_ms = (monotonic() - start) * 1000
        peak_overrun_ms = max(peak_overrun_ms, elapsed_ms - budget_ms)
        timed_out += status == "timeout"
        if not frames or not frames[-1].candidates:
            return dict(winner=None, moves=moves, stop=status, timeouts=timed_out, peak_overrun_ms=peak_overrun_ms)
        move = frames[-1].candidates[0].move
        position, _ = apply_move(position, move)
        moves.append(move)
    raise AssertionError("A completed game cannot place more discs than the number of squares.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", action="append", type=Path, required=True)
    parser.add_argument("--case", action="append", required=True, help="Full ID in tuning.json")
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--depth", type=int, help="Fixed depth; defaults to timed iterative deepening")
    parser.add_argument("--budget-ms", type=int, default=2400)
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--policy", action="append", type=int)
    parser.add_argument("--nodes", type=int, default=0)
    parser.add_argument("--controller", type=int, default=0, choices=range(4),
                        help="0 legacy iterations, 1 adaptive endgame, 2 margin, 3 WDL")
    parser.add_argument("--trace", action="store_true", help="Hash all completed snapshots, including PV and proofs")
    parser.add_argument("--scores", action="store_true", help="Include the value of each returned candidate")
    parser.add_argument("--opponent-policy", type=int, help="Play a colour-swapped pair on each named start")
    args = parser.parse_args()
    fixture = Path(__file__).resolve().parents[1] / "tests/fixtures/exai/tuning.json"
    cases = {row["id"]: row for row in json.loads(fixture.read_text())}
    builds = [(path.name, sha256(path.read_bytes()).hexdigest(), NativeExCore(path.resolve()), policy)
              for path in args.build for policy in args.policy or [0]]
    for name in args.case:
        row = cases[name]
        position = parse_legacy_board("\n".join(row["rows"]), side_to_move=Cell[row["turn"].upper()],
                                      victory=Victory(row["victory"]))
        if args.opponent_policy is not None:
            for binary, digest, core, policy in builds:
                for black, white in ((policy, args.opponent_policy), (args.opponent_policy, policy)):
                    result = game(position, core, black, white, args.budget_ms)
                    print(json.dumps(dict(binary=binary, sha256=digest, case=name, budget_ms=args.budget_ms,
                                          black=black, white=white, **result)), flush=True)
            continue
        for repeat in range(args.repeat):
            for binary, digest, core, policy in builds[::1 if repeat % 2 == 0 else -1]:
                snapshots = []
                cpu = process_time()
                start = monotonic()
                status = core.search_midgame(
                    position, deadline=start + args.budget_ms / 1000, depth_limit=args.depth or 128,
                    all_candidates=args.all, node_limit=args.nodes, fixed=args.depth is not None, endgame_mode=args.controller,
                    policy=policy, on_snapshot=lambda completed, snapshot: snapshots.append((completed, snapshot)),
                )
                wall_ms = (monotonic() - start) * 1000
                result = dict(binary=binary, sha256=digest, case=name, repeat=repeat, policy=policy,
                              all_candidates=args.all, budget_ms=args.budget_ms, fixed_depth=args.depth,
                              node_limit=args.nodes, controller=args.controller, status=status, wall_ms=round(wall_ms, 3),
                              cpu_ms=round((process_time() - cpu) * 1000, 3))
                if args.trace:
                    trace = [asdict(frame) for _, frame in snapshots]
                    result["trace_sha256"] = sha256(json.dumps(trace, sort_keys=True).encode()).hexdigest()
                    result["checkpoints"] = len(trace)
                if snapshots:
                    captured, snapshot = snapshots[-1]
                    line_digest = sha256(json.dumps([asdict(line) for line in snapshot.candidates],
                                                    sort_keys=True).encode()).hexdigest()
                    result.update(solved=snapshot.solved, wdl=snapshot.wdl, completed_ms=round((captured - start) * 1000, 3), depth=snapshot.depth,
                                  move=snapshot.candidates[0].move if snapshot.candidates else None,
                                  score=snapshot.utility, legal=snapshot.legal_count, nodes=snapshot.nodes,
                                  tt_hits=snapshot.tt_hits, tt_cuts=snapshot.tt_cutoffs,
                                  threads=snapshot.threads, reduction_trials=snapshot.reduction_trials,
                                  reduction_cuts=snapshot.reduction_cuts, lines_sha256=line_digest,
                                  fail_high=snapshot.aspiration_high, fail_low=snapshot.aspiration_low,
                                  retry_nodes=snapshot.retry_nodes)
                    if args.scores:
                        result["scores"] = [(line.move, line.utility) for line in snapshot.candidates]
                print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
