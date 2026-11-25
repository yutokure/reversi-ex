import importlib
import multiprocessing
import os
import struct
from dataclasses import replace
from functools import partial
from hashlib import blake2b
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
import unittest
from time import monotonic, sleep
from unittest.mock import patch

from reversi_ex.ai import runtime as search_runtime, worker
from reversi_ex.ai.profiles import resolve_profile
from reversi_ex.ai.result import EngineResult, ExCandidate
from reversi_ex.ai.runtime import SearchKind, SearchReply, SearchRequest, SearchRuntime
from reversi_ex.ai.search import search_ex
from reversi_ex.application.configuration import AiSeatConfig, MatchSettings
from reversi_ex.application.game import GameSession
from reversi_ex.application.match import MoveApplied
from reversi_ex.domain import initial_position, legal_moves


def wait_for_reply(probe: worker.ProbeWorker) -> worker.ProbeReply:
    deadline = monotonic() + 15
    while monotonic() < deadline:
        if (reply := probe.poll()) is not None:
            return reply
        sleep(0.01)
    raise AssertionError("No terminal probe reply")


def slow_probe(_kind, _reply_path):
    sleep(30)


def ex_iteration_reply(request, depth):
    if request.scoring_id in ("actual_discs", "wdl"):
        candidates = tuple(ExCandidate(move.coordinate, depth, value_kind="ex_points", scoring_id="ex_pt_v2_most",
                                       depth=depth, bound="exact", completeness="estimated")
                           for move in legal_moves(request.position))
        return SearchReply(request, "incomplete", EngineResult(
            candidates, "uncomputed", request.side_to_move, request.scoring_id, "search", "incomplete",
            depth, completeness="uncomputed", asset_id="builtin",
        ))
    return SearchReply(request, "complete", EngineResult(
        (), "ex_points", request.side_to_move, "ex_pt_v2_most", "search", "complete",
        depth, score=depth, completeness="estimated",
    ))


def ex_completes_iteration_after_stop(request, _resolution, _deadline, stopped, connection):
    with connection:
        if request.seed:
            connection.send((monotonic(), ex_iteration_reply(request, 1)))
        Path(request.document_id).touch()
        if not stopped.wait(3):
            raise AssertionError("EX worker was never signalled")
        connection.send((monotonic(), ex_iteration_reply(request, 2)))
        connection.send((None, ex_iteration_reply(request, 2)))


def ex_hangs_after_progress(request, _resolution, _deadline, _stopped, connection):
    with connection:
        Path(request.document_id).write_text(str(os.getpid()), encoding="ascii")
        if request.seed:
            first = monotonic()
            connection.send((first, ex_iteration_reply(request, 1)))
            connection.send((monotonic(), ex_iteration_reply(request, 2)))
            connection.send((first, ex_iteration_reply(request, 1)))
        connection.send((0.0, ex_iteration_reply(request, 3)))
        connection.send((monotonic() + 10, ex_iteration_reply(request, 4)))
        connection.send((monotonic(), SearchReply(request, "failed")))
        if request.seed == 2:
            stale = replace(request, settings_revision=request.settings_revision + 1)
            connection.send((monotonic(), ex_iteration_reply(stale, 5)))
        sleep(30)


def ex_hangs_mid_frame(request, _resolution, _deadline, _stopped, connection):
    Path(request.document_id).write_text(str(os.getpid()), encoding="ascii")
    os.write(connection.fileno(), struct.pack("!i", 100) + b"a")
    sleep(30)


def ex_native_process_exit(request, resolution, deadline, stopped, connection):
    from reversi_ex.ai.ex_core import _CORE_DISABLED

    if not _CORE_DISABLED:
        os._exit(17)
    search_runtime._ex_worker(request, resolution, deadline, stopped, connection)


def ex_interrupt_final_send(request, resolution, deadline, stopped, connection, *, marker, stall, expire=False):
    class InterruptedConnection:
        def send(self, message):
            completed_at, _ = message
            if completed_at is not None:
                connection.send(message)
            else:
                marker.write_text(str(os.getpid()), encoding="ascii")
                if stall:
                    sleep(30)

    with connection:
        if expire:
            deadline = monotonic()
        search_runtime._ex_worker(request, resolution, deadline, stopped, InterruptedConnection())


class RuntimeTests(unittest.TestCase):
    def test_native_crash_probe_is_bounded_until_manual_retry(self):
        board = initial_position(width=4, height=4)
        profile = replace(resolve_profile("ex", "very_hard"), level=2)
        def request(engine, index):
            job = SearchRequest(SearchKind.GAME, "ex-recovery", index, index, board, profile, 0, board.side_to_move)
            self.assertTrue(engine.submit(job))
            until = monotonic() + 4
            while monotonic() < until:
                if (reply := engine.poll(job)) is not None:
                    return reply
                sleep(.001)
            self.fail("No terminal reply during recovery")

        with patch.object(search_runtime, "_ex_worker", ex_native_process_exit):
            engine = SearchRuntime()
            try:
                self.assertEqual(request(engine, 0).status, "failed")
                self.assertEqual(request(engine, 1).result.backend, "ex-python-fallback")
                engine._ex_retry_at = monotonic()
                self.assertEqual(request(engine, 2).status, "failed")
                engine._ex_retry_at = monotonic()
                for i in (3, 4):
                    self.assertEqual(request(engine, i).result.backend, "ex-python-fallback")
                self.assertEqual(engine._ex_crashes, 2)
                engine.reconnect_ex()
                self.assertEqual(request(engine, 5).status, "failed")
                self.assertEqual(engine._ex_crashes, 1)
            finally:
                engine.close()
                self.assertTrue(engine.wait_closed(3))

    def test_transient_crash_recovers_for_both_native_profiles(self):
        from reversi_ex.ai.ex_core import available_core
        from reversi_ex.ai.profiles import set_ex_experiment
        from reversi_ex.storage.legacy_board import parse_legacy_board

        if available_core() is None:
            self.skipTest("Needs a native core for the successful retry")

        def run(engine, board, profile, index):
            request = SearchRequest(SearchKind.GAME, "ex-probe", index, index, board, profile, 0, board.side_to_move)
            self.assertTrue(engine.submit(request))
            end = monotonic() + 5
            while monotonic() < end:
                if (reply := engine.poll(request)) is not None:
                    return reply
                sleep(.002)
            self.fail("EX did not answer")

        native = resolve_profile("ex", "very_hard")
        exact = parse_legacy_board("\n".join(["#" * 64] * 63 + ["#BW.#BW.##W..#".ljust(64, "#")]))
        for manual, board, profile in (
            (False, initial_position(width=4, height=4), replace(native, level=2)),
            (True, exact, set_ex_experiment(native, True)),
        ):
            with self.subTest(profile=profile.engine_version):
                engine = SearchRuntime()
                try:
                    with patch.object(search_runtime, "_ex_worker", ex_native_process_exit):
                        self.assertEqual(run(engine, board, profile, 0).status, "failed")
                    self.assertTrue(run(engine, board, profile, 1).result.backend.startswith("ex-python"))
                    if manual:
                        engine.reconnect_ex()
                    else:
                        engine._ex_retry_at = monotonic()
                    self.assertTrue(run(engine, board, profile, 2).result.backend.startswith("ex-native-"))
                    self.assertFalse(engine._ex_python_only)
                    self.assertFalse(engine._reconnect_ex.is_set())
                    self.assertEqual(engine._ex_crashes, 0)
                finally:
                    engine.close()
                    self.assertTrue(engine.wait_closed(3))

    def test_ex_startup_timeout_has_a_phase_and_can_be_retried(self):
        board = initial_position(width=4, height=4)
        profile = replace(resolve_profile("ex", "very_hard"), level=2)
        engine = SearchRuntime()
        try:
            for index, limit in enumerate((0., 3.)):
                job = SearchRequest(SearchKind.ANALYSIS, "startup", index, index, board, profile, 0, board.side_to_move)
                with patch.object(search_runtime, "_EX_STARTUP_TIMEOUT", limit):
                    engine.submit(job)
                    until = monotonic() + 5
                    while (reply := engine.poll(job)) is None and monotonic() < until:
                        sleep(.001)
                    self.assertIsNotNone(reply)
                    if index == 0:
                        self.assertEqual(reply.status, "startup_timeout")
                        self.assertIn("startup limit during", reply.error)
                    else:
                        self.assertEqual(reply.status, "complete")
                        self.assertTrue(reply.result.candidates)
                        self.assertEqual(len(engine.ex_startup_ms), 4)
        finally:
            engine.close()
            self.assertTrue(engine.wait_closed(3))

    def test_unexpected_native_exit_restarts_within_the_python_backend(self):
        board = initial_position(width=4, height=4)
        profile = replace(resolve_profile("ex", "very_hard"), level=2)
        with patch.object(search_runtime, "_ex_worker", ex_native_process_exit):
            runtime = SearchRuntime()
            try:
                for expected in ("failed", "complete"):
                    request = SearchRequest(SearchKind.GAME, "native-crash", 0, 0, board, profile, 0, board.side_to_move)
                    self.assertTrue(runtime.submit(request))
                    deadline = monotonic() + 4
                    while (reply := runtime.poll(request)) is None and monotonic() < deadline:
                        sleep(.005)
                    self.assertIsNotNone(reply)
                    self.assertEqual(reply.status, expected)
                    if expected == "failed":
                        self.assertIn("next search will use Python", reply.error)
                    else:
                        self.assertEqual(reply.result.backend, "ex-python-fallback")
                        self.assertIn(reply.result.candidates[0].move, {move.coordinate for move in legal_moves(board)})
            finally:
                runtime.close()
                self.assertTrue(runtime.wait_closed(3))

    @unittest.skipUnless(os.name == "posix", "POSIX connection framing")
    def test_ex_watchdog_reaps_a_worker_stuck_in_a_partial_frame(self):
        board = initial_position()
        profile = resolve_profile("ex", "very_easy")
        with TemporaryDirectory() as directory:
            marker = Path(directory) / "worker"
            request = SearchRequest(SearchKind.GAME, str(marker), 0, 0, board, profile, 0, board.side_to_move)
            with patch.object(search_runtime, "_ex_worker", ex_hangs_mid_frame):
                runtime = SearchRuntime()
                try:
                    self.assertTrue(runtime.submit(request))
                    deadline = monotonic() + 2
                    reply = None
                    while reply is None and monotonic() < deadline:
                        reply = runtime.poll(request)
                        if reply is None:
                            sleep(0.005)
                    self.assertIsNotNone(reply)
                    self.assertEqual(reply.status, "timeout")
                    self.assertNotIn(int(marker.read_text()), [child.pid for child in multiprocessing.active_children()])
                finally:
                    runtime.close()
                    self.assertTrue(runtime.wait_closed(2))

    def test_ex_worker_reuses_process_and_recovers_from_exit(self):
        board = initial_position()
        profile = resolve_profile("ex", "very_easy")
        game = SearchRequest(SearchKind.GAME, "game", 0, 0, board, profile, 0, board.side_to_move)
        study = replace(game, kind=SearchKind.ANALYSIS, document_id="study", job_id="study-job")
        runtime = SearchRuntime()

        def run(request):
            self.assertTrue(runtime.submit(request))
            deadline = monotonic() + 3
            while monotonic() < deadline:
                reply = runtime.poll(request)
                if reply is not None:
                    self.assertEqual(reply.request, request)
                    self.assertTrue(reply.result.candidates)
                    return runtime._ex_process.process
                sleep(0.005)
            self.fail("No EX reply")

        try:
            first = run(game)
            self.assertIs(run(study), first)
            first.kill()
            first.join(1)
            replacement = run(game)
            self.assertIsNot(replacement, first)
            self.assertTrue(replacement.is_alive())
        finally:
            runtime.close()
            self.assertTrue(runtime.wait_closed(3))

    def test_real_ex_game_checkpoint_is_applied_once_after_watchdog_or_lost_final_reply(self):
        for scenario, difficulty, budget_ms in (
            ("watchdog", "easy", 300),
            ("disconnect", "very_easy", 300),
            ("no_depth", "very_easy", 300),
            ("invalidate", "easy", 1000),
        ):
            with self.subTest(scenario=scenario), TemporaryDirectory() as directory:
                marker = Path(directory) / "worker-pid"
                board = initial_position()
                profile = replace(resolve_profile("ex", difficulty), budget_ms=budget_ms)
                game = GameSession.start(
                    board, settings=MatchSettings(black=AiSeatConfig(profile), white=None),
                    match_id="ex-watchdog",
                )
                target = partial(ex_interrupt_final_send, marker=marker, stall=scenario in ("watchdog", "invalidate"),
                                 expire=scenario == "no_depth")
                with (patch.object(search_runtime, "_ex_worker", target),
                      patch.object(game, "accept_ai_reply", wraps=game.accept_ai_reply) as accept):
                    runtime = SearchRuntime()
                    try:
                        self.assertEqual(game.update(runtime), ())
                        request = game._game_request
                        deadline = monotonic() + 4
                        while not marker.exists() and monotonic() < deadline:
                            sleep(0.005)
                        self.assertTrue(marker.exists())
                        if scenario == "invalidate":
                            game.pause()
                        events = ()
                        while monotonic() < deadline:
                            events = game.update(runtime)
                            if accept.called or (scenario == "invalidate" and runtime._active is None):
                                break
                            sleep(0.005)
                        pid = int(marker.read_text(encoding="ascii"))
                        self.assertNotIn(pid, [child.pid for child in multiprocessing.active_children()])
                        if scenario == "invalidate":
                            accept.assert_not_called()
                            self.assertIsNone(runtime._active)
                            self.assertIsNone(runtime.poll(request))
                            self.assertEqual(game.events, ())
                        elif scenario == "no_depth":
                            accept.assert_called_once()
                            self.assertEqual(game.ai_reply.status, "failed")
                            self.assertEqual(game.events, ())
                        else:
                            accept.assert_called_once()
                            self.assertEqual(len(events), 1, game.ai_reply)
                            [played] = events
                            self.assertIsInstance(played, MoveApplied)
                            result = search_ex(board, profile)
                            self.assertEqual(result.depth, profile.level)
                            status = "timeout" if scenario == "watchdog" else "partial"
                            self.assertEqual(accept.call_args.args[0],
                                             SearchReply(request, status, replace(result, status=status)))
                            seed_bytes = f"{game.match_id}:{int(board.side_to_move)}:0".encode()
                            seed = int.from_bytes(blake2b(seed_bytes, digest_size=8).digest())
                            pool = result.candidates[:2 if difficulty == "easy" else 3]
                            expected = Random(seed).choice(pool).move
                            self.assertNotEqual(expected, result.candidates[0].move)
                            self.assertEqual(played.move.coordinate, expected)
                            self.assertIn(expected, {move.coordinate for move in legal_moves(board)})
                            self.assertEqual(game.update(runtime), ())
                            self.assertEqual(game.events, (played,))
                    finally:
                        runtime.close()
                        self.assertTrue(runtime.wait_closed(3))

    def test_ex_watchdog_reaps_and_returns_latest_eligible_checkpoint(self):
        for seed, scoring_id in ((1, None), (1, "actual_discs"), (1, "wdl"), (0, None), (2, None)):
            with self.subTest(seed=seed, scoring_id=scoring_id), TemporaryDirectory() as directory:
                marker = Path(directory) / "worker-pid"
                board = initial_position()
                request = SearchRequest(SearchKind.ANALYSIS, str(marker), 0, 0, board,
                                        resolve_profile("ex", "very_easy"), 0, board.side_to_move,
                                        seed, scoring_id)
                with patch.object(search_runtime, "_ex_worker", ex_hangs_after_progress):
                    runtime = SearchRuntime()
                    try:
                        self.assertTrue(runtime.submit(request))
                        reply = None
                        deadline = monotonic() + 3
                        while reply is None and monotonic() < deadline:
                            reply = runtime.poll(request)
                            if reply is None:
                                sleep(0.005)
                        self.assertIsNotNone(reply)
                        self.assertEqual(reply.request, request)
                        pid = int(marker.read_text(encoding="ascii"))
                        self.assertNotIn(pid, [child.pid for child in multiprocessing.active_children()])
                        if seed == 2:
                            self.assertEqual((reply.status, reply.result), ("failed", None))
                            self.assertIn("wrong request", reply.error)
                        elif seed:
                            self.assertEqual(reply.status, "timeout")
                            result = reply.result
                            self.assertIsNotNone(result)
                            self.assertEqual((result.status, result.depth), ("timeout", 2))
                            if scoring_id in ("actual_discs", "wdl"):
                                self.assertEqual((result.value_kind, result.scoring_id, result.score,
                                                  result.termination_reason), ("uncomputed", scoring_id, None, "timeout"))
                                self.assertTrue(result.candidates)
                            else:
                                self.assertEqual(result.score, 2)
                        else:
                            self.assertEqual((reply.status, reply.result), ("timeout", None))
                    finally:
                        runtime.close()
                        self.assertTrue(runtime.wait_closed(3))

    def test_explicit_ex_stop_uses_the_parent_cutoff_and_invalidation_discards_everything(self):
        for action, seed, scoring_id in (("stop", 1, None), ("stop", 0, None), ("invalidate", 1, None),
                                         ("stop", 1, "actual_discs"), ("stop", 1, "wdl")):
            with self.subTest(action=action, pre_stop_checkpoint=seed), TemporaryDirectory() as directory:
                marker = Path(directory) / "worker-ready"
                board = initial_position()
                request = SearchRequest(SearchKind.ANALYSIS, str(marker), 0, 0, board,
                                        resolve_profile("ex", "master"), 0, board.side_to_move, seed, scoring_id)
                with patch.object(search_runtime, "_ex_worker", ex_completes_iteration_after_stop):
                    runtime = SearchRuntime()
                    try:
                        runtime.submit(request)
                        deadline = monotonic() + 3
                        while not marker.exists() and monotonic() < deadline:
                            sleep(0.005)
                        self.assertTrue(marker.exists())
                        if action == "invalidate":
                            runtime.cancel(request)
                        else:
                            runtime.stop_analysis(request)
                        reply = None
                        deadline = monotonic() + 2
                        while monotonic() < deadline:
                            reply = runtime.poll(request)
                            if reply is not None or runtime._active is None:
                                break
                            sleep(0.005)
                        if action == "invalidate":
                            self.assertIsNone(reply)
                            self.assertIsNone(runtime._active)
                        elif seed:
                            self.assertEqual((reply.status, reply.result.status, reply.result.depth),
                                             ("partial", "partial", 1))
                            if scoring_id in ("actual_discs", "wdl"):
                                self.assertEqual(reply.result.termination_reason, "cancelled")
                                self.assertIsNone(reply.result.score)
                                self.assertTrue(reply.result.candidates)
                        else:
                            self.assertEqual((reply.status, reply.result), ("cancelled", None))
                    finally:
                        runtime.close()
                        self.assertTrue(runtime.wait_closed(3))

    def test_importing_entry_point_does_not_start_pygame(self):
        with patch.dict("sys.modules", {"reversi_ex.presentation.startup": None}):
            importlib.import_module("reversi_ex.__main__")

    def test_spawn_returns_deterministic_result_from_another_process(self):
        probe = worker.ProbeWorker("spawn")
        try:
            reply = wait_for_reply(probe)
            self.assertEqual(reply, {"worker_pid": probe.pid, "result": {"value": 338350}, "error": None})
            self.assertNotEqual(reply["worker_pid"], os.getpid())
        finally:
            probe.close()
        self.assertNotIn(probe.pid, [child.pid for child in multiprocessing.active_children()])

    def test_close_while_active_and_run_again(self):
        with patch.object(worker, "_run_probe", slow_probe):
            stopped = worker.ProbeWorker("spawn")
        try:
            self.assertIsNone(stopped.poll())
        finally:
            stopped.close()
        self.assertNotIn(stopped.pid, [child.pid for child in multiprocessing.active_children()])

        retry = worker.ProbeWorker("spawn")
        try:
            self.assertEqual(wait_for_reply(retry)["result"], {"value": 338350})
        finally:
            retry.close()

    def test_worker_deadline_terminates_and_reaps_job(self):
        with patch.object(worker, "_run_probe", slow_probe):
            probe = worker.ProbeWorker("spawn", timeout=0)
        try:
            reply = wait_for_reply(probe)
            self.assertIsNone(reply["result"])
            self.assertEqual(reply["error"], "Probe exceeded its deadline")
        finally:
            probe.close()
        self.assertNotIn(probe.pid, [child.pid for child in multiprocessing.active_children()])

    def test_missing_generation_probe_is_explicit(self):
        with patch.dict("sys.modules", {"reversi_ex.generation.probe": None}):
            with self.assertRaisesRegex(RuntimeError, "Generation probe is unavailable"):
                worker._probe("generation")
