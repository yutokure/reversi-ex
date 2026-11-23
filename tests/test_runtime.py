import importlib
import multiprocessing
import os
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from time import monotonic, sleep
from unittest.mock import patch

from reversi_ex.ai import runtime as search_runtime, worker
from reversi_ex.ai.profiles import resolve_profile
from reversi_ex.ai.result import EngineResult, ExCandidate
from reversi_ex.ai.runtime import SearchKind, SearchReply, SearchRequest, SearchRuntime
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
    if request.scoring_id == "actual_discs":
        candidates = tuple(ExCandidate(move.coordinate, depth, value_kind="ex_points", scoring_id="ex_pt_v2_most",
                                       depth=depth, bound="exact", completeness="estimated")
                           for move in legal_moves(request.position))
        return SearchReply(request, "incomplete", EngineResult(
            candidates, "uncomputed", request.side_to_move, "actual_discs", "search", "incomplete",
            depth, completeness="uncomputed", asset_id="builtin",
        ))
    return SearchReply(request, "complete", EngineResult(
        (), "ex_points", request.side_to_move, "ex_pt_v2_most", "search", "complete",
        depth, score=depth, completeness="estimated",
    ))


def ex_completes_iteration_after_stop(request, _resolution, ready, stopped, connection):
    with connection:
        ready.set()
        if request.seed:
            connection.send((monotonic(), ex_iteration_reply(request, 1)))
        Path(request.document_id).touch()
        if not stopped.wait(3):
            raise AssertionError("EX worker was never signalled")
        connection.send((monotonic(), ex_iteration_reply(request, 2)))
        connection.send((None, ex_iteration_reply(request, 2)))


def ex_hangs_after_progress(request, _resolution, ready, _stopped, connection):
    with connection:
        Path(request.document_id).write_text(str(os.getpid()), encoding="ascii")
        ready.set()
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


class RuntimeTests(unittest.TestCase):
    def test_ex_watchdog_reaps_and_returns_latest_eligible_checkpoint(self):
        for seed, scoring_id in ((1, None), (1, "actual_discs"), (0, None), (2, None)):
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
                            if scoring_id == "actual_discs":
                                self.assertEqual((result.value_kind, result.scoring_id, result.score),
                                                 ("uncomputed", "actual_discs", None))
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
                                         ("stop", 1, "actual_discs")):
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
                            if scoring_id == "actual_discs":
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
