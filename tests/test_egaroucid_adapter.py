"""RX03 adapter behavior and opt-in tests against the pinned Generic build."""

from contextlib import contextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from reversi_ex.ai import native
from reversi_ex.ai.profiles import DifficultyId, EngineId, resolve_profile
from reversi_ex.domain.board import Cell, Position, Victory
from reversi_ex.domain.rules import apply_move, legal_moves


BRIDGE = Path(__file__).resolve().parents[1] / "native/egaroucid_bridge/build/egaroucid-bridge-generic.exe"
INITIAL = "." * 27 + "WB......BW" + "." * 27
CELLS = {".": Cell.EMPTY, "B": Cell.BLACK, "W": Cell.WHITE, "#": Cell.WALL}


def position(board=INITIAL, *, side=Cell.BLACK, victory=Victory.MOST, width=8):
    return Position.from_rows(
        [[CELLS[cell] for cell in board[start:start + width]] for start in range(0, len(board), width)],
        side_to_move=side, victory=victory,
    )


def profile(difficulty=DifficultyId.VERY_EASY, **overrides):
    return replace(resolve_profile(EngineId.EGAROUCID, difficulty), **overrides)


READY = {
    "event": "ready", "engine_id": "egaroucid", "engine_version": profile().engine_version,
    "protocol": 1, "cpu_target": "Generic", "levels": [1, 3, 18], "book_loaded": True,
}
STARTED = {"event": "started", "level": 1, "book": False}
COMPLETED = {
    "event": "completed", "profile": {"method": "level_capped", "level": 1, "book": False},
    "move": "d3", "after_board": "".join(".BW"[stone] for stone in apply_move(position(), (3, 2))[0].stones),
    "after_turn": "W", "depth": 1, "mpc_percent": 100,
    "score": {
        "kind": "egaroucid_disc_difference", "policy": "winner_gets_empties", "unit": "disc",
        "perspective": "side_to_move", "bound": "unreported", "source": "search", "value": 5,
    },
}
DONE = {"event": "done"}


class AdapterTest(unittest.TestCase):
    @contextmanager
    def bridge(self, *events, hello=READY, delay=0, stay_open=False):
        """Run a real child with a controlled protocol transcript."""
        script = """
import json, sys, time
hello, events, delay, stay_open = json.loads(sys.argv[1])
if hello is not None:
    print(json.dumps(hello), flush=True)
    if hello['event'] == 'ready':
        job = json.loads(sys.stdin.readline())['job_id']
        time.sleep(delay)
        for event in events:
            if isinstance(event, dict):
                event.setdefault('job_id', job)
            print(json.dumps(event), flush=True)
if stay_open:
    time.sleep(30)
"""
        children = []

        def launch(_):
            child = subprocess.Popen(
                [sys.executable, "-u", "-c", script, json.dumps((hello, events, delay, stay_open))],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
            children.append(child)
            return child

        with patch.object(native, "_start_bridge", side_effect=launch):
            yield
        self.assertEqual(len(children), 1)
        [child] = children
        self.assertIsNotNone(child.returncode, "adapter returned before reaping the child")
        self.assertTrue(child.stdin.closed)
        self.assertTrue(child.stdout.closed)

    def test_capability_and_profile_errors_do_not_launch(self):
        cases = (
            (position(INITIAL[:48]), profile(), "unsupported_board_size"),
            (position("#" + INITIAL[1:]), profile(), "unsupported_walls"),
            (position(victory=Victory.LEAST), profile(), "unsupported_victory"),
            (position("BW" + "." * 62), profile(), "outside_eval_domain"),
            (position(), resolve_profile(EngineId.EX, DifficultyId.EASY), "unsupported_engine"),
            (position(), profile(DifficultyId.NORMAL), "unsupported_level"),
            (position(), profile(DifficultyId.HARD), "unsupported_level"),
            (position(), profile(DifficultyId.MASTER), "unsupported_search_mode"),
            (position(), profile(DifficultyId.VERY_HARD, book_enabled=False), "unsupported_book_policy"),
            (position(), profile(level=True), "unsupported_level"),
            (position(), profile(budget_ms=0), "timeout"),
        )
        with patch.object(native, "_start_bridge") as launch:
            for board, setting, status in cases:
                with self.subTest(status=status):
                    result = native.search_native(board, setting)
                    self.assertEqual((result.status, result.candidates, result.score), (status, (), None))
            launch.assert_not_called()

    def test_terminal_uses_true_disc_difference_without_bridge(self):
        with patch.object(native, "_start_bridge") as launch:
            for board, color, score in (("B" * 61 + "...", Cell.WHITE, -61), ("." * 64, Cell.BLACK, 0)):
                result = native.search_native(position(board, side=color), profile(DifficultyId.MASTER))
                self.assertEqual((result.status, result.candidates, result.source), ("complete", (), "rules"))
                self.assertEqual((result.score, result.perspective, result.bound), (score, color, "exact"))
                self.assertEqual((result.value_kind, result.scoring_id), ("terminal_disc_difference", "actual_discs"))
            launch.assert_not_called()

    def test_concrete_startup_failures(self):
        with TemporaryDirectory() as folder:
            missing = native.search_native(position(), profile(), bridge_path=Path(folder) / "missing.exe")
        self.assertEqual(missing.status, "bridge_missing")
        for error, status in ((OSError("bad executable"), "launch_failed"), (OSError("wrong CPU"), "cpu_unsupported")):
            if status == "cpu_unsupported":
                error.winerror = 216
            with self.subTest(status=status), patch.object(native.subprocess, "Popen", side_effect=error):
                self.assertEqual(native.search_native(position(), profile()).status, status)
        cases = (
            (READY | {"protocol": True}, "protocol_error"),
            (READY | {"engine_version": "other"}, "engine_version_mismatch"),
            (READY | {"levels": [3, 18]}, "unsupported_level"),
            (READY | {"book_loaded": False}, "book_initialization_failed"),
            ({"event": "error", "job_id": None, "code": "eval_initialization_failed"}, "eval_initialization_failed"),
        )
        for hello, status in cases:
            with self.subTest(status=status), self.bridge(hello=hello):
                self.assertEqual(native.search_native(position(), profile()).status, status)
        with self.bridge(hello=None, stay_open=True), patch.object(native, "_STARTUP_TIMEOUT", 0.1):
            self.assertEqual(native.search_native(position(), profile()).status, "startup_timeout")

    def test_wrong_job_order_types_legality_and_after_state_are_rejected(self):
        cases = (
            (COMPLETED, DONE),
            (STARTED, DONE),
            (STARTED, COMPLETED | {"job_id": "previous"}, DONE),
            (STARTED, COMPLETED | {"score": COMPLETED["score"] | {"value": False}}, DONE),
            (STARTED, COMPLETED | {"score": COMPLETED["score"] | {"source": "book"}}, DONE),
            (STARTED, COMPLETED | {"profile": COMPLETED["profile"] | {"book": 0}}, DONE),
            (STARTED, COMPLETED | {"depth": True}, DONE),
            (STARTED, COMPLETED | {"move": "a1"}, DONE),
            (STARTED, COMPLETED | {"after_turn": "B"}, DONE),
            (STARTED, COMPLETED | {"after_board": INITIAL}, DONE),
            (STARTED, COMPLETED, DONE | {"job_id": "previous"}),
            (STARTED, ["not", "an", "object"]),
        )
        for events in cases:
            with self.subTest(events=events), self.bridge(*events):
                result = native.search_native(position(), profile(budget_ms=500))
                self.assertEqual((result.status, result.candidates), ("protocol_error", ()))

    def test_search_timeout_only_keeps_completed_same_job_stage(self):
        slow = profile(DifficultyId.VERY_HARD, budget_ms=250)
        with self.bridge(STARTED, COMPLETED, delay=1, stay_open=True):
            result = native.search_native(position(), slow)
        self.assertEqual((result.status, result.candidates), ("timeout", ()))

        with self.bridge(STARTED, COMPLETED, {"event": "started", "level": 18, "book": True}, stay_open=True):
            result = native.search_native(position(), slow)
        self.assertEqual((result.status, result.completeness, result.source), ("timeout", "level_1", "search"))
        self.assertEqual((result.candidates[0].move, result.score, result.depth), ((3, 2), 5, 1))

        with self.bridge(STARTED, COMPLETED):
            result = native.search_native(position(), profile(budget_ms=500))
        self.assertEqual((result.status, result.candidates), ("bridge_exited", ()))

    def test_cancel_discards_checkpoint_and_next_process_completes(self):
        with patch.object(native, "_start_bridge") as launch:
            cancelled = native.search_native(position(), profile(), cancelled=lambda: True)
            self.assertEqual(cancelled.status, "cancelled")
            launch.assert_not_called()

        with self.bridge(STARTED, COMPLETED, stay_open=True):
            with patch.object(native, "_completed_result", wraps=native._completed_result) as checkpoint:
                result = native.search_native(
                    position(), profile(DifficultyId.VERY_HARD), cancelled=lambda: checkpoint.called,
                )
        self.assertEqual((result.status, result.candidates), ("cancelled", ()))

        with self.bridge(STARTED, COMPLETED, DONE):
            result = native.search_native(position(), profile(budget_ms=500))
        self.assertEqual((result.status, result.completeness), ("complete", "level_1"))


@unittest.skipUnless(os.environ.get("REVERSI_EX_NATIVE_BRIDGE_TEST") == "1", "needs the pinned Generic build")
class PinnedBridgeTest(unittest.TestCase):
    def test_real_levels_and_book_provenance(self):
        board = position()
        legal = {move.coordinate for move in legal_moves(board)}
        cases = (
            (DifficultyId.VERY_EASY, "level_1", "search", 1),
            (DifficultyId.EASY, "level_3", "search", 3),
            (DifficultyId.VERY_HARD, "level_18", "book", None),
        )
        for difficulty, stage, source, depth in cases:
            with self.subTest(difficulty=difficulty):
                result = native.search_native(board, profile(difficulty, budget_ms=1500))
                self.assertEqual((result.status, result.completeness, result.source), ("complete", stage, source))
                [candidate] = result.candidates
                self.assertIn(candidate.move, legal)
                self.assertEqual(candidate.pv, ())
                self.assertEqual(candidate.score, result.score)
                self.assertEqual((result.depth, result.perspective, result.bound), (depth, Cell.BLACK, "unreported"))
                self.assertEqual((result.value_kind, result.scoring_id), ("egaroucid_disc_difference", "egaroucid_discs"))

    def test_real_forced_pass_negates_score_for_original_turn(self):
        board = position(".B" + "W" * 62)
        self.assertEqual(legal_moves(board), ())
        result = native.search_native(board, profile(budget_ms=1500))
        self.assertEqual((result.status, result.passed, result.perspective), ("complete", Cell.BLACK, Cell.BLACK))
        [candidate] = result.candidates
        self.assertEqual((candidate.move, candidate.score, result.score), ((0, 0), -64, -64))

    def test_real_missing_asset_is_reported(self):
        popen = subprocess.Popen
        with TemporaryDirectory() as folder:
            def launch(*args, **kwargs):
                return popen(*args, **(kwargs | {"cwd": folder}))

            with patch.object(native.subprocess, "Popen", side_effect=launch):
                result = native.search_native(position(), profile(), bridge_path=BRIDGE)
        self.assertEqual((result.status, result.candidates), ("hash_initialization_failed", ()))
