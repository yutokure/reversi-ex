"""Observe the 100/200 ms dense-board failure through the real all-candidate path."""
import argparse
from functools import partial
import json
from multiprocessing import get_context
from math import ceil
from pathlib import Path
from runpy import run_path
from statistics import median
from time import monotonic, sleep, thread_time
from unittest.mock import patch

from reversi_ex.ai import runtime, search
from reversi_ex.ai.runtime import SearchKind, SearchRequest, SearchRuntime
from reversi_ex.application.configuration import AiSeatConfig, MatchSettings
from reversi_ex.application.game import GameSession
from reversi_ex.domain import Cell, Mode, opponent


def worker(stats, request, resolution, deadline, stopped, connection):
    start = monotonic()
    stats[0] = start
    stats[1] = deadline - start
    root_iter = search._Search.root_iteration
    make_result = search._iteration_result

    def measure_iteration(*args, **kwargs):
        entered = monotonic()
        if not stats[2]:
            stats[2] = entered - start
        try:
            return root_iter(*args, **kwargs)
        finally:
            stats[3] += monotonic() - entered

    def convert(*args, **kwargs):
        entered = monotonic()
        try:
            return make_result(*args, **kwargs)
        finally:
            stats[4] += monotonic() - entered

    class Publish:
        def send(self, message):
            entered = monotonic()
            completion, _ = message
            if completion is None:
                stats[6] = entered
            else:
                stats[7] = completion
            connection.send(message)
            if completion is not None:
                stats[5] += monotonic() - entered

    with patch.object(search._Search, 'root_iteration', measure_iteration), patch.object(search, '_iteration_result', convert):
        runtime._ex_worker(request, resolution, deadline, stopped, Publish())


def trial(options):
    getboards = run_path(str(Path(__file__).with_name('benchmark-exf-runtime.py')))['boards']
    board = getboards()['dense64']
    stats = get_context('spawn').RawArray('d', 8)
    with patch.object(runtime, '_ex_worker', partial(worker, stats)):
        engine = SearchRuntime()
        try:
            for rep in range(options.repeats + 1):
                levels = ('very_easy', 'easy') if rep % 2 == 0 else ('easy', 'very_easy')
                for level in levels:
                    seat = AiSeatConfig.choose('ex', level)
                    game = GameSession.start(board, settings=MatchSettings(black=seat, white=seat),
                                             mode=Mode.SANDBOX, match_id="dense-timing")
                    request = SearchRequest(**game._request_fields(SearchKind.GAME))
                    game._game_request = request
                    stats[:] = (0.,) * len(stats)
                    start = monotonic()
                    if not engine.submit(request):
                        raise RuntimeError('Search rejected')
                    while (reply := engine.poll(request)) is None:
                        if monotonic() - start > 5:
                            raise RuntimeError('No terminal response')
                        sleep(.0005)
                    seen = monotonic()
                    result = reply.result
                    n = len(result.candidates) if result else 0
                    # Observe the ordinary per-candidate legality check separately from the
                    # commit. The immutable board permits replaying the same check afterward.
                    valid_start = monotonic()
                    valid = all(game._legal(candidate.move) for candidate in result.candidates) if result else False
                    validated = monotonic()
                    game.accept_ai_reply(reply)
                    accepted = monotonic()
                    record = dict(level=level, priming=rep == 0, index=rep, status=reply.status,
                                  source=result.source if result else None, depth=result.depth if result else None,
                                  move=result.candidates[0].move if n else None, candidates=n,
                                  legal_candidates=valid, placed=game.latest.last_move is not None,
                                  response_ms=1000 * (seen - start), work_deadline_ms=1000 * stats[1],
                                  pre_ms=1000 * (stats[0] - start), geometry_eval_ms=1000 * stats[2],
                                  iterations_ms=1000 * stats[3], convert_ms=1000 * stats[4],
                                  checkpoint_send_ms=1000 * stats[5], final_return_ms=1000 * (seen - stats[6]) if stats[6] else None,
                                  validate_ms=1000 * (validated - valid_start), accept_commit_ms=1000 * (accepted - validated))
                    print(json.dumps(record), flush=True)
        finally:
            engine.close()
            if not engine.wait_closed(5):
                raise RuntimeError('Worker failed to close')


def first_capture(position, coordinate):
    topology = position.topology
    if not topology.contains(coordinate):
        return False
    x, y = coordinate
    index = y * topology.width + x
    stones = position.stones
    if stones[index] != Cell.EMPTY or topology.wall_mask[index]:
        return False
    own = position.side_to_move
    enemy = opponent(own)
    for direction, neighbor in enumerate(topology.neighbors[index]):
        if neighbor < 0 or stones[neighbor] != enemy:
            continue
        step = topology.neighbors[neighbor][direction]
        while step >= 0 and stones[step] == enemy:
            step = topology.neighbors[step][direction]
        if step >= 0 and stones[step] == own:
            return True
    return False


def compare_validation(repeats):
    from reversi_ex.presentation.game import _legal_squares

    getboards = run_path(str(Path(__file__).with_name('benchmark-exf-runtime.py')))['boards']
    for case, board in getboards().items():
        session = GameSession.start(board, mode=Mode.SANDBOX)
        legal = tuple(_legal_squares(board))
        all_cells = [board.topology.coordinates(i) for i in range(len(board.stones))]
        coordinates = [*all_cells, (-1, 0), (True, 1), (), [0, 0]]
        if any(session._legal(c) != first_capture(board, c) for c in coordinates):
            raise ValueError("First-capture legality disagrees with the original scan")
        for mode in ('product', 'first-capture', 'warm-set', 'cold-set'):
            times = []
            for _ in range(repeats):
                if mode == 'cold-set':
                    _legal_squares.cache_clear()
                start = thread_time()
                if mode == 'product':
                    valid = all(session._legal(c) for c in legal)
                elif mode == 'first-capture':
                    valid = all(first_capture(board, c) for c in legal)
                else:
                    squares = _legal_squares(board)
                    valid = all(board.topology.contains(c) and c in squares for c in legal)
                times.append(1000 * (thread_time() - start))
                if not valid:
                    raise ValueError("Rejected a legal candidate")
            times.sort()
            print(json.dumps(dict(case=case, mode=mode, n=len(legal), trials=len(times),
                                  cpu_ms=[median(times), times[ceil(.95 * len(times)) - 1], times[-1]])))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repeats', type=int, default=3)
    parser.add_argument('--validate-only', action='store_true', help='Time equivalent GUI candidate checks in CPU ms.')
    options = parser.parse_args()
    if options.repeats < 1:
        parser.error('--repeats must be positive')
    if options.validate_only:
        compare_validation(options.repeats)
    else:
        trial(options)
