"""Measure EX through the same supervisor as the game; emit one JSON record per request."""
import argparse
from dataclasses import replace
from functools import partial
import json
from multiprocessing import get_context
import os
from random import Random
from time import monotonic, sleep
from unittest.mock import patch

from reversi_ex.ai import runtime
from reversi_ex.ai.ex_core import NativeExCore
from reversi_ex.ai.profiles import DifficultyId, resolve_profile
from reversi_ex.ai.runtime import SearchKind, SearchRequest, SearchRuntime
from reversi_ex.domain import Cell, Victory, apply_move, initial_position, legal_moves, resolve_turn
from reversi_ex.storage.legacy_board import parse_legacy_board


def run(engine, position, level, kind, *, owner="exf-latency", poll_ms=.5, budget=None, stop_ms=None, stamps=None):
    profile = resolve_profile("ex", level)
    if budget is not None:
        profile = replace(profile, budget_ms=budget)
    request = SearchRequest(kind, owner, position.position_hash, 0, position, profile, 0, position.side_to_move)
    if stamps is not None:
        stamps[:] = (0.,) * len(stamps)
    started = monotonic()
    if not engine.submit(request):
        raise RuntimeError("Request rejected")
    stopped = False
    stop_at = None
    while monotonic() - started < profile.budget_ms / 1000 + 6:
        reply = engine.poll(request)
        if reply is not None:
            break
        if stop_ms is not None and not stopped and (monotonic() - started) * 1000 >= stop_ms:
            stop_at = monotonic()
            engine.stop_analysis(request)
            stopped = True
        sleep(poll_ms / 1000)
    else:
        engine.cancel(request)
        raise RuntimeError("No terminal supervisor response")
    elapsed = (monotonic() - started) * 1000
    result = reply.result
    record = dict(ms=round(elapsed, 3), budget=profile.budget_ms, over=elapsed > profile.budget_ms,
                status=reply.status, error=reply.error, move=result.candidates[0].move if result and result.candidates else None,
                depth=result.depth if result else None, backend=result.backend if result else None,
                source=result.source if result else None, value=result.score if result else None)

    if stamps is not None:
        worker_in, native_in, native_out, last_checkpoint, worker_out = stamps

        def delta(end, begin):
            return round(1000 * (end - begin), 3) if end and begin else None

        record.update(pre_ms=delta(worker_in, started), work_ms=delta(worker_out, worker_in),
                      native_ms=delta(native_out, native_in), completed_ms=delta(last_checkpoint, started),
                      return_ms=delta(started + elapsed / 1000, worker_out),
                      stop_reply_ms=delta(started + elapsed / 1000, stop_at),
                      asset=result.asset_id if result else None, expected_backend=profile.engine_version)
    return record


def clock_worker(stamps, request, resolution, deadline, stopped, connection):
    """Observe product boundaries without modifying the worker deadline or the IPC message."""
    target = NativeExCore.search_midgame

    class TimedConnection:
        def send(self, message):
            completed, _reply = message
            if completed is None:
                stamps[4] = monotonic()
            else:
                stamps[3] = completed
            connection.send(message)

    def timed_native(core, *args, **kwargs):
        stamps[1] = monotonic()
        try:
            return target(core, *args, **kwargs)
        finally:
            stamps[2] = monotonic()

    stamps[0] = monotonic()
    with patch.object(NativeExCore, "search_midgame", timed_native):
        runtime._ex_worker(request, resolution, deadline, stopped, TimedConnection())


def cohort(options):
    positions = boards()
    names = tuple(positions)
    offset = options.trial % len(names)
    rotated = names[offset:] + names[:offset]
    stamps = get_context("spawn").RawArray("d", 5)
    with patch.object(runtime, "_ex_worker", partial(clock_worker, stamps)):
        for level in options.levels:
            for kind in (SearchKind.GAME, SearchKind.ANALYSIS):
                engine = SearchRuntime()
                try:
                    for i, name in enumerate(rotated):
                        record = run(engine, positions[name], level, kind, stamps=stamps, poll_ms=options.poll_ms,
                                     budget=options.budget)
                        emit(dict(trial=options.trial, case=name, level=level, kind=kind.name.lower(), cold=i == 0,
                                  affinity=sorted(os.sched_getaffinity(0)), startup_ms=getattr(engine, "ex_startup_ms", None),
                                  **record))
                    if kind == SearchKind.ANALYSIS:
                        name = rotated[0]
                        record = run(engine, positions[name], level, kind, stamps=stamps, stop_ms=40)
                        emit(dict(trial=options.trial, case=name, level=level, kind="stop", cold=False, **record))
                finally:
                    closing = monotonic()
                    engine.close()
                    done = engine.wait_closed(5)
                    emit(dict(trial=options.trial, kind="reap", origin=kind.name.lower(), level=level, done=done,
                              ms=round(1000 * (monotonic() - closing), 3)))


def cancellation_checks(trial):
    board = boards()["standard"]
    profile = resolve_profile("ex", "master")
    for cold in (True, False):
        for kind in (SearchKind.GAME, SearchKind.ANALYSIS):
            engine = SearchRuntime()
            try:
                if not cold:
                    run(engine, board, "very_easy", kind)
                request = SearchRequest(kind, "exf-cancel", board.position_hash, 0, board, profile,
                                        0, board.side_to_move)
                submitted = monotonic()
                if not engine.submit(request):
                    raise RuntimeError("Cancellation probe rejected")
                sleep(.010 if cold else .070)
                stop = monotonic()
                if kind == SearchKind.ANALYSIS:
                    engine.stop_analysis(request)
                else:
                    engine.cancel(request)
                called = monotonic()
                while monotonic() - stop < 5:
                    with engine._condition:
                        pending = request.job_id in engine._pending
                        active = engine._active is not None and engine._active.request == request
                    if not (pending or active):
                        break
                    sleep(.0005)
                retired = monotonic()
                reply = engine.poll(request)
                next_job = run(engine, board, "very_easy", SearchKind.GAME)
                legal = {move.coordinate for move in legal_moves(board)}
                emit(dict(trial=trial, cold=cold, kind=kind.name.lower(),
                          stop_at_ms=round(1000 * (stop - submitted), 3),
                          call_ms=round(1000 * (called - stop), 3),
                          retire_ms=round(1000 * (retired - stop), 3), retired=not (pending or active),
                          status=reply.status if reply else None,
                          depth=reply.result.depth if reply and reply.result else None,
                          stale_after_followup=engine.poll(request) is not None,
                          next_legal=next_job["move"] in legal, next=next_job))
            finally:
                closing = monotonic()
                engine.close()
                emit(dict(trial=trial, cold=cold, kind="reap", origin=kind.name.lower(),
                          done=engine.wait_closed(5), ms=round(1000 * (monotonic() - closing), 3)))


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
    parser.add_argument("--budget", type=int, help="Override a cohort budget, e.g. Master's 3s/10s choices.")
    parser.add_argument("--trial", type=int, help="Run a matched cohort; rotate the cold board by trial number.")
    parser.add_argument("--cancel-checks", type=int, metavar="TRIAL", help="Observe cold/warm discard, stop and reuse.")
    options = parser.parse_args()
    if options.host:
        host()
    elif options.cancel_checks is not None:
        cancellation_checks(options.cancel_checks)
    elif options.trial is not None:
        cohort(options)
    else:
        measure(options)
