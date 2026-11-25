"""Exercise recovery and arbitration while an EX worker is loading its core."""

from dataclasses import replace
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import Mock, patch

from reversi_ex.ai import runtime
from reversi_ex.ai.profiles import resolve_profile
from reversi_ex.ai.runtime import SearchKind, SearchRequest, SearchRuntime
from reversi_ex.domain import initial_position, legal_moves


class StalledCoreLoad:
    """Model a live child after Python imports, before its DLL returns."""

    def __init__(self, launched_at):
        self.launched_at = launched_at
        self.startup = [launched_at, launched_at, 0]
        self.installation = runtime.core_installation()
        self.process = Mock()
        self.process.is_alive.return_value = True
        self.ready = Event()
        self.closed = Event()

    def close(self):
        self.closed.set()


class ExPreparationTests(unittest.TestCase):
    def setUp(self):
        self.ex = replace(resolve_profile("ex", "very_hard"), budget_ms=400)
        self.board = initial_position(width=4, height=4)
        self.runtime = SearchRuntime()
        self.addCleanup(self.close_runtime)

    def close_runtime(self):
        self.runtime.close()
        self.assertTrue(self.runtime.wait_closed(4))

    def search(self, index):
        request = SearchRequest(SearchKind.GAME, "core-timeout", index, index, self.board,
                                self.ex, 0, self.board.side_to_move)
        self.assertTrue(self.runtime.submit(request))
        until = monotonic() + 5
        while monotonic() < until:
            if (reply := self.runtime.poll(request)) is not None:
                return reply
            sleep(.005)
        self.fail("EX never returned a final response")

    def test_stalled_core_load_allows_next_game_request_to_use_python(self):
        # The watchdog already expired for this child. A Python-only child
        # is real and must return a legal move through the ordinary worker.
        expired = StalledCoreLoad(monotonic() - runtime._EX_STARTUP_TIMEOUT - 1)
        start_process = runtime._ExProcess

        def launch(python_only, preload_core):
            return start_process(python_only, preload_core) if python_only else expired

        with patch.object(runtime, "_ExProcess", side_effect=launch):
            failed = self.search(0)
            self.assertEqual(failed.status, "startup_timeout")
            self.assertIn("core initialization", failed.error)
            self.assertTrue(expired.closed.is_set())
            reply = self.search(1)
        self.assertIsNotNone(reply.result, reply)
        self.assertEqual(reply.result.backend, "ex-python-fallback")
        self.assertIn(reply.result.candidates[0].move, {move.coordinate for move in legal_moves(self.board)})

    def test_egaroucid_game_preparation_preempts_an_idle_ex_core_load(self):
        launched = Event()
        warming = Event()
        stalled = StalledCoreLoad(monotonic())

        def launch(_python_only, _preload_core):
            launched.set()
            return stalled

        def warm(_profile, _cancelled):
            warming.set()
            return "bridge_missing"

        position = initial_position()
        profile = resolve_profile("egaroucid", "normal")
        request = SearchRequest(SearchKind.GAME, "switch-engine", 0, 0, position, profile, 0, position.side_to_move)
        # A scheduled timeout cannot release the slot within this observation.
        # prepare_native reserves it before the game can submit a search job.
        with (patch.object(runtime, "_EX_STARTUP_TIMEOUT", 60),
              patch.object(runtime, "_ExProcess", side_effect=launch),
              patch.object(self.runtime, "native_profile_status", return_value=None),
              patch.object(self.runtime._native, "warm", side_effect=warm)):
            self.runtime.prewarm_ex(self.ex)
            self.assertTrue(launched.wait(3))
            self.assertEqual(self.runtime.prepare_native(request), "native_preparing")
            self.assertTrue(warming.wait(3), "The bridge stayed behind an unclaimed EX warm-up")
            self.assertTrue(stalled.closed.is_set())
