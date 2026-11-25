"""Measure EX through the same supervisor as the game; emit one JSON record per request."""
import argparse
from dataclasses import replace
import json
from random import Random
from time import monotonic, sleep

from reversi_ex.ai.profiles import DifficultyId, resolve_profile
from reversi_ex.ai.runtime import SearchKind, SearchRequest, SearchRuntime
from reversi_ex.domain import Cell, Victory, apply_move, initial_position, legal_moves, resolve_turn
from reversi_ex.storage.legacy_board import parse_legacy_board


def run(engine, position, level, kind, *, owner="exf-latency", poll_ms=.5, budget=None, stop_ms=None):
    profile = resolve_profile("ex", level)
    if budget is not None:
        profile = replace(profile, budget_ms=budget)
    request = SearchRequest(kind, owner, position.position_hash, 0, position, profile, 0, position.side_to_move)
    started = monotonic()
    if not engine.submit(request):
        raise RuntimeError("Request rejected")
    stopped = False
    while monotonic() - started < profile.budget_ms / 1000 + 6:
        reply = engine.poll(request)
        if reply is not None:
            break
        if stop_ms is not None and not stopped and (monotonic() - started) * 1000 >= stop_ms:
            engine.stop_analysis(request)
            stopped = True
        sleep(poll_ms / 1000)
    else:
        engine.cancel(request)
        raise RuntimeError("No terminal supervisor response")
    elapsed = (monotonic() - started) * 1000
    result = reply.result
    return dict(ms=round(elapsed, 3), budget=profile.budget_ms, over=elapsed > profile.budget_ms,
                status=reply.status, error=reply.error, move=result.candidates[0].move if result and result.candidates else None,
                depth=result.depth if result else None, backend=result.backend if result else None,
                source=result.source if result else None, value=result.score if result else None)


def boards():
    random = Random(2026112601)
    standard = initial_position()
    for _ in range(19):
        turn = resolve_turn(standard)
        standard = apply_move(turn.position, random.choice(legal_moves(turn.position)).coordinate)[0]
    special = parse_legacy_board("...#..\n..W..#\n#BWB..\n.WWB.#\n....B.\n....#.", victory=Victory.LEAST)
    dense = parse_legacy_board("\n".join("".join(random.choices(".BW#", weights=(23, 37, 37, 3), k=64))
                                         for _ in range(64)))
    return {"standard": standard, "wall-least": special, "dense64": dense}


def emit(record):
    print(json.dumps(record, separators=(",", ":")), flush=True)


def host():
    import sys
    engine = SearchRuntime()
    try:
        for line in sys.stdin:
            job = json.loads(line)
            board = parse_legacy_board(job["board"], side_to_move=Cell(job["side"]), victory=Victory(job["rule"]))
            emit(run(engine, board, job["level"], SearchKind.GAME, owner=job["owner"]))
    finally:
        engine.close()
        if not engine.wait_closed(5):
            raise RuntimeError("Worker failed to close")


def measure(options):
    positions = boards()
    for level in options.levels:
        engine = SearchRuntime()
        try:
            for i in range(options.repeats):
                for name, board in positions.items():
                    record = run(engine, board, level, SearchKind.GAME, poll_ms=options.poll_ms)
                    emit(dict(level=level, case=name, cold=i == 0 and name == "standard", kind="game",
                              startup_ms=getattr(engine, "ex_startup_ms", None), **record))
            for name in ("standard", "dense64"):
                emit(dict(level=level, case=name, cold=False, kind="analysis",
                          **run(engine, positions[name], level, SearchKind.ANALYSIS)))
            emit(dict(level=level, case="standard", cold=False, kind="stop",
                      **run(engine, positions["standard"], level, SearchKind.ANALYSIS, stop_ms=40)))
        finally:
            start = monotonic()
            engine.close()
            if not engine.wait_closed(5):
                raise RuntimeError("Worker failed to close")
            emit(dict(kind="reap", level=level, ms=1000 * (monotonic() - start)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", action="store_true", help="Serve one match player's persistent worker on JSONL stdin.")
    parser.add_argument("--levels", nargs="+", choices=[d.value for d in DifficultyId], default=[d.value for d in DifficultyId])
    parser.add_argument("--poll-ms", type=float, default=.5)
    parser.add_argument("--repeats", type=int, default=5)
    options = parser.parse_args()
    if options.host:
        host()
    else:
        measure(options)
