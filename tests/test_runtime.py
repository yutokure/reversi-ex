import importlib
import multiprocessing
import os
import unittest
from time import monotonic, sleep
from unittest.mock import patch

from reversi_ex.ai import worker


def wait_for_reply(probe: worker.ProbeWorker) -> worker.ProbeReply:
    deadline = monotonic() + 15
    while monotonic() < deadline:
        if (reply := probe.poll()) is not None:
            return reply
        sleep(0.01)
    raise AssertionError("No terminal probe reply")


def slow_probe(_kind, _reply_path):
    sleep(30)


class RuntimeTests(unittest.TestCase):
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
