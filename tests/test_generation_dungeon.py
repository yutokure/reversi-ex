import json
import multiprocessing
import os
import subprocess
import unittest
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from time import monotonic, sleep
from unittest.mock import patch

from reversi_ex.application.dungeon import DungeonRequest, DungeonRuntime
from reversi_ex.domain import Cell, Victory, legal_moves
from reversi_ex.generation import DungeonFailureReason, DungeonGenerationError, DungeonWorker, generate_dungeon
from reversi_ex.generation._runtime import generation_runtime
from reversi_ex.generation.dungeon import _floor_mask, _position, _run_generation


ROOT = Path(__file__).resolve().parents[1]
REFERENCE = os.environ.get("REVERSI_GENERATION_REFERENCE")


def _audit_candidates():
    with generation_runtime() as js:
        tickets = js.execute("normalMixedTickets()", timeout_sec=2)
        requests = js.call("candidateRequests", 16, 16, timeout_sec=2)
        reports = [js.call("generateDungeonAttempt", {**request, "include_meta": True}, timeout_sec=2)
                   for request in requests]
    return tickets, reports


def _audit_fallback():
    with generation_runtime() as js:
        request = {"width": 17, "height": 13, "seed": 2897}
        js.eval("DungeonGenRegistry.get('axis-gallery').algorithm = () => { throw Error('fixture failure'); }", timeout_sec=2)
        fallback = js.call("generateDungeonAttempt", request, timeout_sec=2)
        field = js.call("generateDungeonAttempt", {**request, "generator_id": "field"}, timeout_sec=2)
    return fallback, field


def _slow_generation(*_args):
    sleep(30)


def _run_generation_with_script(script, *args):
    @contextmanager
    def fixture_runtime():
        with generation_runtime() as js:
            js.eval(script, timeout_sec=2)
            yield js

    with patch("reversi_ex.generation._runtime.generation_runtime", fixture_runtime):
        _run_generation(*args)


def _run_generation_with_fallback(*args):
    _run_generation_with_script(
        "DungeonGenRegistry.get('axis-gallery').algorithm = () => { throw Error('fixture failure ' + 'x'.repeat(1000)); }",
        *args,
    )


def _run_generation_with_retry_error(*args):
    _run_generation_with_script("""
        const normalAttempt = generateDungeonAttempt;
        generateDungeonAttempt = (request) => {
          if (request.generator_id !== null) throw Error('retry fixture failure');
          return normalAttempt(request);
        };
    """, *args)


def _run_generation_with_worker_exit(*args):
    @contextmanager
    def fixture_runtime():
        with generation_runtime() as js:
            call = js.call

            def exit_during_retry(name, request, **options):
                if request["generator_id"] is not None:
                    raise SystemExit(7)
                return call(name, request, **options)

            with patch.object(js, "call", side_effect=exit_during_retry):
                yield js

    with patch("reversi_ex.generation._runtime.generation_runtime", fixture_runtime):
        _run_generation(*args)


class DungeonGenerationTests(unittest.TestCase):
    def _runtime_reply(self, width, height, seed, *, timeout=15):
        runtime = DungeonRuntime(timeout=timeout)
        request = DungeonRequest(width, height, seed, Victory.MOST)
        try:
            runtime.submit(request)
            deadline = monotonic() + timeout + 5
            while (reply := runtime.poll(request)) is None:
                self.assertLess(monotonic(), deadline)
                sleep(0.01)
            self.assertEqual(reply.request, request)
            return reply
        finally:
            runtime.close()
            runtime.wait_closed()

    def test_public_result_uses_domain_dimensions_victory_and_wall_overrides(self):
        result = generate_dungeon(11, 9, seed=843, victory=Victory.LEAST)
        self.assertEqual((result.seed, result.generator_id, result.position.victory), (843, "grid", Victory.LEAST))
        self.assertEqual((result.position.topology.width, result.position.topology.height), (11, 9))
        self.assertEqual(result.position.side_to_move, Cell.BLACK)
        self.assertEqual(result.wall_overrides, ((5, 3),))
        self.assertFalse(result.floor_mask[3][5])
        self.assertEqual(result.position.cell_at((5, 3)), Cell.BLACK)
        self.assertEqual(len(result.attempts), 1)
        self.assertTrue(legal_moves(result.position))
        self.assertEqual(result.rng_version, "mulberry32-v1")

    def test_fixed_map_uses_original_data_with_clipping_and_padding(self):
        result = generate_dungeon(16, 16, seed=5486)
        self.assertEqual(result.generator_id, "geo-fixed-labyrinth")
        self.assertEqual(result.attempts[0].source_size, (21, 15))
        self.assertEqual(result.floor_mask[-1], (False,) * 16)
        self.assertEqual(result.position.position_hash, "9775c7eaf8eb870343a2a2887821ab74")

    def test_seed_replay_and_bounded_same_candidate_retries(self):
        seed = (1 << 66) + 827
        result = generate_dungeon(8, 8, seed=seed)
        self.assertEqual(result, generate_dungeon(8, 8, seed=seed))
        self.assertEqual(result.seed, seed)
        self.assertEqual(result.generator_id, "asphalt-flatlands")
        self.assertEqual([attempt.seed for attempt in result.attempts], [827, 828, 829, 830])
        self.assertEqual({attempt.generator_id for attempt in result.attempts}, {result.generator_id})
        self.assertEqual([attempt.playable for attempt in result.attempts], [False, False, False, True])
        self.assertTrue(all(attempt.diagnostics for attempt in result.attempts[:-1]))
        self.assertEqual(result.position.position_hash, "bddfa0783529689be455fad7cce2124f")

    def test_unplayable_fixed_map_exhaustion_is_explicit(self):
        with self.assertRaisesRegex(DungeonGenerationError, "geo-fixed-labyrinth produced no playable opening") as failure:
            generate_dungeon(40, 40, seed=5486)
        attempts = failure.exception.attempts
        self.assertEqual(len(attempts), 8)
        self.assertTrue(all(attempt.generator_id == "geo-fixed-labyrinth" for attempt in attempts))
        self.assertFalse(any(attempt.playable for attempt in attempts))

    def test_runtime_reports_seed_and_all_attempts_on_fixed_map_exhaustion(self):
        seed = (1 << 66) + 5486
        reply = self._runtime_reply(40, 40, seed)
        self.assertIsNone(reply.position)
        self.assertIsNone(reply.source)
        self.assertIn("produced no playable opening", reply.error)
        info = reply.provenance
        self.assertEqual((info.seed, info.generator_id, info.actual_generator_id),
                         (seed, "geo-fixed-labyrinth", "geo-fixed-labyrinth"))
        self.assertEqual(info.generator_version, "465c38e74a9cd9450c31bc2f9a09e75082e7ff6f")
        self.assertEqual(info.rng_version, "mulberry32-v1")
        self.assertIs(info.failure_reason, DungeonFailureReason.NO_PLAYABLE_OPENING)
        self.assertEqual([attempt.seed for attempt in info.attempts], list(range(5486, 5494)))
        for attempt in info.attempts:
            self.assertFalse(attempt.playable)
            self.assertFalse(attempt.used_fallback)
            self.assertIn("Neither side has a legal opening move.", attempt.diagnostics)

    def test_runtime_reports_real_addon_fallback_with_bounded_diagnostics(self):
        with patch("reversi_ex.generation.dungeon._run_generation", _run_generation_with_fallback):
            reply = self._runtime_reply(17, 13, 2897)
        self.assertIsNone(reply.error)
        self.assertTrue(legal_moves(reply.position) or legal_moves(reply.position, Cell.WHITE))
        self.assertEqual(reply.source.generator_id, "axis-gallery")
        info = reply.provenance
        self.assertEqual((info.seed, info.generator_id, info.actual_generator_id), (2897, "axis-gallery", "field"))
        self.assertIsNone(info.failure_reason)
        attempt, = info.attempts
        self.assertTrue(attempt.used_fallback)
        self.assertTrue(attempt.playable)
        detail, = attempt.diagnostics
        self.assertIn("fixture failure", detail)
        self.assertLessEqual(len(detail), 512)

    def test_runtime_reports_completed_attempts_on_a_generation_exception(self):
        with patch("reversi_ex.generation.dungeon._run_generation", _run_generation_with_retry_error):
            reply = self._runtime_reply(40, 40, 5486)
        self.assertIn("retry fixture failure", reply.error)
        self.assertIsNone(reply.position)
        self.assertIsNone(reply.source)
        info = reply.provenance
        self.assertIs(info.failure_reason, DungeonFailureReason.GENERATION_ERROR)
        self.assertEqual((info.seed, info.generator_id), (5486, "geo-fixed-labyrinth"))
        attempt, = info.attempts
        self.assertEqual(attempt.seed, 5486)
        self.assertFalse(attempt.playable)

    def test_runtime_reports_a_timeout_without_guessing_which_generator_ran(self):
        with patch("reversi_ex.generation.dungeon._run_generation", _slow_generation):
            reply = self._runtime_reply(8, 8, 5602, timeout=0)
        self.assertIsNone(reply.position)
        self.assertIs(reply.provenance.failure_reason, DungeonFailureReason.TIMEOUT)
        self.assertEqual(reply.provenance.seed, 5602)
        self.assertIsNone(reply.provenance.generator_id)
        self.assertIsNone(reply.provenance.actual_generator_id)
        self.assertEqual(reply.provenance.attempts, ())

    def test_runtime_recovers_last_completed_attempt_after_worker_exit(self):
        with patch("reversi_ex.generation.dungeon._run_generation", _run_generation_with_worker_exit):
            reply = self._runtime_reply(40, 40, 5486)
        self.assertIsNone(reply.position)
        self.assertIn("exited with code 7", reply.error)
        info = reply.provenance
        self.assertIs(info.failure_reason, DungeonFailureReason.WORKER_EXIT)
        self.assertEqual((info.seed, info.generator_id), (5486, "geo-fixed-labyrinth"))
        attempt, = info.attempts
        self.assertEqual(attempt.seed, 5486)
        self.assertFalse(attempt.playable)

    def test_async_worker_success_timeout_and_cancel_reap_children(self):
        with DungeonWorker(40, 9, seed=5602) as worker:
            self.assertNotEqual(worker.pid, os.getpid())
            deadline = monotonic() + 15
            while (result := worker.poll()) is None:
                self.assertLess(monotonic(), deadline)
                sleep(0.01)
            self.assertEqual(result.generator_id, "field")
            self.assertIs(worker.poll(), result)
        self.assertNotIn(worker.pid, [child.pid for child in multiprocessing.active_children()])

        with patch("reversi_ex.generation.dungeon._run_generation", _slow_generation):
            with DungeonWorker(8, 8, seed=5602, timeout=0) as expired:
                with self.assertRaisesRegex(DungeonGenerationError, "exceeded its deadline"):
                    expired.poll()
            self.assertNotIn(expired.pid, [child.pid for child in multiprocessing.active_children()])

            cancelled = DungeonWorker(8, 8, seed=5602)
            self.assertIsNone(cancelled.poll())
            cancelled.close()
        cancelled.close()
        self.assertNotIn(cancelled.pid, [child.pid for child in multiprocessing.active_children()])

    def test_reject_invalid_dimensions_seed_and_victory(self):
        for width, height, seed, victory in ((7, 8, 1, Victory.MOST), (8, 41, 1, Victory.MOST),
                                            (8, 8, True, Victory.MOST), (8, 8, 1, "most")):
            with self.subTest(width=width, height=height, seed=seed, victory=victory):
                with self.assertRaises(ValueError):
                    generate_dungeon(width, height, seed=seed, victory=victory)

    def test_legacy_fallback_preserves_selected_id_and_diagnostics(self):
        with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn")) as pool:
            fallback, field = pool.submit(_audit_fallback).result(timeout=15)
        self.assertEqual(fallback["generator_id"], "axis-gallery")
        self.assertEqual(fallback["actual_generator_id"], "field")
        self.assertIn("fixture failure", fallback["diagnostics"][0])
        self.assertEqual(fallback["board"], field["board"])
        self.assertEqual(fallback["random_draws"], field["random_draws"])

    @unittest.skipUnless(REFERENCE, "pinned checkout not supplied")
    def test_all_candidates_match_the_live_reference_on_a_16_by_16_board(self):
        output = subprocess.check_output([
            "node", str(ROOT / "tools" / "build-generation-pack.cjs"), REFERENCE, "--oracle-candidates",
        ], encoding="utf-8", timeout=45)
        inventory = json.loads((ROOT / "docs" / "dungeon-generators.json").read_text(encoding="utf-8"))
        with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn")) as pool:
            tickets, reports = pool.submit(_audit_candidates).result(timeout=20)
        self.assertEqual(tickets, [entry["id"] for entry in inventory["candidates"] for _ in range(entry["tickets"])])
        self.assertEqual([report["generator_id"] for report in reports], list(dict.fromkeys(tickets)))
        self.assertEqual(reports, json.loads(output))
        for report in reports:
            with self.subTest(generator=report["generator_id"]):
                self.assertEqual(report["diagnostics"], [])
                self.assertEqual(report["actual_generator_id"], report["generator_id"])
                position = _position(16, 16, _floor_mask(report["terrain"]), report, Victory.MOST)
                board = ["".join(".BW#"[position.cell_at((x, y))] for x in range(16)) for y in range(16)]
                self.assertEqual(board, report["board"])
                self.assertTrue(legal_moves(position) or legal_moves(position, Cell.WHITE))
