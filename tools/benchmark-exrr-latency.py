"""Time one product profile on the real SearchRuntime, including the first cold request.

Select the tested Python package with PYTHONPATH and its matching C++ library
with REVERSI_EX_NATIVE_CORE. The script never changes the worker deadline.
"""

import argparse
from dataclasses import replace
from functools import partial
from hashlib import sha256
import json
from multiprocessing import get_context
import os
from pathlib import Path
from random import Random
from time import monotonic, sleep
from unittest.mock import patch

from reversi_ex.ai import runtime
from reversi_ex.ai.ex_core import NativeExCore
from reversi_ex.ai.profiles import resolve_profile
from reversi_ex.domain import BoardTopology, Cell, Mode, Position, Victory, apply_move, initial_position, legal_moves, resolve_turn


def measured_worker(stamps, request, resolution, deadline, stopped, connection):
    search = NativeExCore.search_midgame

    def measured_search(core, *args, **kwargs):
        stamps[0] = monotonic()
        try:
            return search(core, *args, **kwargs)
        finally:
            stamps[1] = monotonic()

    class ConnectionClock:
        def send(self, message):
            completed, reply = message
            if completed is not None:
                stamps[2] = completed
                stamps[3] += 1
            connection.send(message)

    with patch.object(NativeExCore, "search_midgame", measured_search):
        runtime._ex_worker(request, resolution, deadline, stopped, ConnectionClock())


def positions():
    rng = Random(318209)
    start = initial_position(Mode.NORMAL)
    for _ in range(20):
        turn = resolve_turn(start)
        start, _ = apply_move(turn.position, rng.choice(legal_moves(turn.position)).coordinate)
    yield "standard-mid", start
    walls = bytes(rng.random() < .02 for _ in range(4096))
    stones = bytes(0 if wall else rng.choice((0, 1, 1, 2, 2)) for wall in walls)
    board = BoardTopology(64, 64, walls)
    for victory in (Victory.MOST, Victory.LEAST):
        yield "dense64-" + victory.value, Position(board, stones, victory=victory)


def run(budget, reserve):
    core_file = Path(os.environ["REVERSI_EX_NATIVE_CORE"]).resolve(strict=True)
    digest = sha256(core_file.read_bytes()).hexdigest()
    code_dir = Path(runtime.__file__).resolve().parent
    identity = sha256()
    for source in sorted(code_dir.glob("*.py")):
        identity.update(source.name.encode() + sha256(source.read_bytes()).digest())
    stamps = get_context("spawn").RawArray("d", 4)
    seat = resolve_profile("ex", "very_hard" if budget == 2400 else "master")
    profile = replace(seat, budget_ms=budget - reserve)
    with patch.object(runtime, "_ex_worker", partial(measured_worker, stamps)):
        engine = runtime.SearchRuntime()
        try:
            for index, (case, position) in enumerate(positions()):
                stamps[:] = (0.,) * len(stamps)
                request = runtime.SearchRequest(runtime.SearchKind.GAME, case, 0, 0, position, profile,
                                                0, position.side_to_move, seed=23817)
                start = monotonic()
                if not engine.submit(request):
                    raise RuntimeError("Request was rejected")
                watchdog = start + budget / 1000 + 2
                while (reply := engine.poll(request)) is None and monotonic() < watchdog:
                    sleep(.0005)
                end = monotonic()
                if reply is None:
                    engine.cancel(request)
                result = reply.result if reply is not None else None
                total = (end - start) * 1000
                record = dict(case=case, position=position.position_hash, budget_ms=budget,
                              search_budget_ms=profile.budget_ms, cold=index == 0,
                              affinity=sorted(os.sched_getaffinity(0)), python_sources=identity.hexdigest(),
                              core_sha256=digest, legal=len(legal_moves(position)),
                              submit_to_native_ms=round((stamps[0] - start) * 1000, 3) if stamps[0] else None,
                              native_ms=round((stamps[1] - stamps[0]) * 1000, 3) if stamps[1] else None,
                              checkpoint_ms=round((stamps[2] - start) * 1000, 3) if stamps[2] else None,
                              checkpoints=int(stamps[3]), reply_ms=round(total, 3),
                              in_budget=reply is not None and total <= budget,
                              in_common_cap=reply is not None and total <= budget + 250,
                              depth=result.depth if result else None, backend=result.backend if result else None,
                              asset=result.asset_id if result else None,
                              status=reply.status if reply else "watchdog", source=result.source if result else None,
                              error=reply.error if reply else None,
                              move=result.candidates[0].move if result and result.candidates else None)
                print(json.dumps(record), flush=True)
        finally:
            begin_close = monotonic()
            engine.close()
            done = engine.wait_closed(5)
            print(json.dumps(dict(budget_ms=budget, closed=done, close_ms=round(1000 * (monotonic() - begin_close), 3))),
                  flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--budget", type=int, choices=(2400, 3000, 6000, 10000), required=True)
    parser.add_argument("--reserve-ms", choices=(0, 250), type=int, default=0,
                        help="Deduct the same IPC/startup allowance from both engines in an equal-response experiment.")
    options = parser.parse_args()
    run(options.budget, options.reserve_ms)
