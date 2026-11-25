"""Exercise the native client with strict transcripts and the pinned bridge."""

from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from reversi_ex.ai import native
from reversi_ex.ai.profiles import DifficultyId, EngineId, resolve_profile
from reversi_ex.ai.result import Candidate, EngineResult
from reversi_ex.ai.runtime import SearchKind, SearchReply, SearchRequest, SearchRuntime
from reversi_ex.analysis.study_analysis import NodeEvaluation
from reversi_ex.application.configuration import AiSeatConfig, AnalysisConfig, MatchSettings
from reversi_ex.application.game import GameSession
from reversi_ex.domain.board import Cell, Position, Victory
from reversi_ex.domain.rules import apply_move, legal_moves, resolve_turn
from reversi_ex.study import StudyDocument
from reversi_ex.study.standard import parse_standard_transcript

from test_native_bridge import AVX2_BRIDGE, BRIDGE, BUILD, INITIAL, SLOW, WHITE
from tests.env_support import temporary_env


def position(board=INITIAL, *, side=Cell.BLACK, victory=Victory.MOST):
    cells = {".": Cell.EMPTY, "B": Cell.BLACK, "W": Cell.WHITE, "#": Cell.WALL}
    return Position.from_rows(
        [[cells[char] for char in board[index:index + 8]] for index in range(0, len(board), 8)],
        side_to_move=side, victory=victory,
    )


def profile(difficulty=DifficultyId.VERY_EASY, **settings):
    return replace(resolve_profile(EngineId.EGAROUCID, difficulty), **settings)


def wait_for_runtime_reply(runtime, request):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        if (reply := runtime.poll(request)) is not None:
            return reply
        sleep(0.005)
    raise AssertionError(f"No reply to {request.job_id}")


def native_request(board, setting, kind=SearchKind.ANALYSIS, owner="study"):
    return SearchRequest(kind, owner, 0, 0, board, setting, 0, board.side_to_move)


def wait_for_native(runtime, request):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        status = runtime.prepare_native(request)
        if status != "native_preparing":
            return status
        sleep(0.005)
    raise AssertionError("Native preparation did not settle")


def wait_until(predicate, timeout=5):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if predicate():
            return True
        sleep(0.005)
    return False


READY = {
    "event": "ready", "protocol": 3, "engine_id": str(EngineId.EGAROUCID),
    "engine_version": profile().engine_version,
    "cpu_target": "Generic", "levels": [1, 3, 6, 10, 18], "time_iterative": True,
}
LEVEL = {"method": "level_capped", "level": 1, "book": False, "book_accuracy": None}
MASTER = {"method": "time_iterative", "level": None, "book": True, "book_accuracy": 0}
STARTED = {"event": "started", "profile": LEVEL}
DONE = {"event": "done", "status": "complete"}


def candidate(move, value, *, depth=1, mpc=100, source="search", bound="unreported"):
    return {
        "move": move, "depth": depth, "mpc_percent": mpc,
        "pv": [{"move": move, "source": source}],
        "score": {
            "kind": "egaroucid_disc_difference", "policy": "winner_gets_empties", "unit": "disc",
            "perspective": "side_to_move", "bound": bound, "source": source, "value": value,
        },
    }


ROOT = candidate("d3", 5)
LISTING = [ROOT, candidate("c4", 4), candidate("f5", 3), candidate("e6", 1)]
COMPLETED = {
    "event": "completed", "profile": LEVEL, **{key: ROOT[key] for key in ("move", "depth", "mpc_percent", "score")},
    "after_board": "".join(".BW"[stone] for stone in apply_move(position(), (3, 2))[0].stones),
    "after_turn": "W", "all_candidates": True, "preliminary": False, "candidates": LISTING,
}
ROOT_ONLY = COMPLETED | {"all_candidates": False, "candidates": [ROOT]}


class AdapterTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(temporary_env("REVERSI_EX_FORCE_GENERIC", "1"))

    @contextmanager
    def bridge(self, *events, hello=READY, delay=0, startup_delay=0, stay_open=False, book_error=False, verify=False):
        """Run a supervised subprocess that returns a controlled transcript."""
        script = """
import json, sys, time
hello, events, delay, startup_delay, stay_open, book_error, verify = json.loads(sys.argv[1])
time.sleep(startup_delay)
if verify:
    print(json.dumps(dict(event='verify_assets', protocol=3, engine_version=hello['engine_version'])), flush=True)
    initialize = sys.stdin.readline()
    if not initialize:
        sys.exit()
    assert json.loads(initialize) == {'op': 'initialize'}
if hello is not None:
    print(json.dumps(hello), flush=True)
    if hello['event'] == 'ready':
        line = sys.stdin.readline()
        if not line:
            sys.exit()
        request = json.loads(line)
        job = request['job_id']
        if request['op'] == 'prepare':
            if book_error:
                print(json.dumps(dict(event='error', job_id=job, code='book_initialization_failed')), flush=True)
                sys.exit()
            print(json.dumps(dict(event='prepared', job_id=job, book=True)), flush=True)
            request = json.loads(sys.stdin.readline())
        job = request['job_id']
        assert request['op'] == 'analyze' and request['budget_ms'] > 0
        if events and events[0].get('event') == 'started':
            assert request['book'] == events[0]['profile']['book']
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
                [sys.executable, "-u", "-c", script,
                 json.dumps((hello, events, delay, startup_delay, stay_open, book_error, verify))],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
            children.append(child)
            return child

        with patch.object(native, "_start_bridge", side_effect=launch):
            yield children
        [child] = children
        self.assertIsNotNone(child.returncode, "adapter returned before reaping the child")
        self.assertTrue(child.stdin.closed)
        self.assertTrue(child.stdout.closed)

    def pinned_files(self, root):
        digests = {}
        for relative, _ in native._BASE_ASSETS + native._BOOK_ASSETS:
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            content = relative.encode("ascii")
            path.write_bytes(content)
            digests[relative] = sha256(content).hexdigest()
        lock = {"upstream": {"commit": READY["engine_version"]}, "assets": digests}
        lock_path = root / "asset-lock.json"
        lock_path.write_text(json.dumps(lock), encoding="utf-8")
        return lock_path, digests

    def test_asset_id_and_cache_revalidate_a_same_size_replacement(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            lock, digests = self.pinned_files(root)
            book, _ = native._BOOK_ASSETS[0]
            (root / book).unlink()  # A book-off job has no dependency on this asset.
            del digests[book]
            canonical = json.dumps(digests, sort_keys=True, separators=(",", ":")).encode("ascii")
            expected_id = "sha256:" + sha256(canonical).hexdigest()
            engine = {"bridge_path": root / "test.exe"}
            with (patch.object(native, "_ASSET_LOCK_PATH", lock),
                  patch.object(native, "_read_digest", wraps=native._read_digest) as read):
                for _ in range(2):
                    with self.bridge(STARTED, COMPLETED, DONE, verify=True):
                        result = native.search_native(position(), profile(budget_ms=500), **engine)
                    self.assertEqual((result.status, result.asset_id), ("complete", expected_id))
                self.assertEqual(read.call_count, 3)

                target = root / "resources/eval_move_ordering_end.egev"
                before = target.stat()
                replacement = target.with_suffix(".replacement")
                replacement.write_bytes(b"!" * before.st_size)
                os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
                replacement.replace(target)
                with self.bridge(verify=True):
                    result = native.search_native(position(), profile(budget_ms=500), **engine)
                self.assertEqual((result.status, result.asset_id, result.candidates),
                                 ("eval_initialization_failed", None, ()))
                self.assertEqual(read.call_count, 4)

    def test_first_missing_or_corrupt_asset_keeps_its_initialization_status(self):
        for relative, status in native._BASE_ASSETS + native._BOOK_ASSETS:
            for missing in (True, False):
                with self.subTest(relative=relative, missing=missing), TemporaryDirectory() as folder:
                    root = Path(folder)
                    lock, _ = self.pinned_files(root)
                    resource = root / relative
                    if missing:
                        resource.unlink()
                    else:
                        resource.write_bytes(b"not the pinned content")
                    with patch.object(native, "_ASSET_LOCK_PATH", lock), self.bridge(verify=True):
                        result = native.search_native(position(), profile(DifficultyId.MASTER),
                                                      bridge_path=root / "test.exe")
                    self.assertEqual((result.status, result.asset_id, result.candidates), (status, None, ()))

    def test_startup_checks_base_assets_book_and_cpu_identity_and_reaps(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            lock, _ = self.pinned_files(root)
            path = root / native._AVX2_EXE
            ready = READY | {"cpu_target": "AVX2"}
            with patch.object(native, "_ASSET_LOCK_PATH", lock):
                with self.bridge(hello=ready, verify=True):
                    self.assertIsNone(native.check_native_startup(path))
                with self.bridge(verify=True):
                    self.assertEqual(native.check_native_startup(path), "protocol_error")
                book, _ = native._BOOK_ASSETS[0]
                (root / book).write_bytes(b"wrong content")
                with self.bridge(hello=ready, verify=True):
                    self.assertEqual(native.check_native_startup(path), "book_initialization_failed")
                with self.bridge(STARTED, COMPLETED, DONE, hello=ready, verify=True):
                    self.assertEqual(native.search_native(position(), profile(budget_ms=500), bridge_path=path).status,
                                     "complete")
                eval_data, _ = native._BASE_ASSETS[1]
                (root / eval_data).unlink()
                with self.bridge(hello=ready, verify=True):
                    self.assertEqual(native.check_native_startup(path), "eval_initialization_failed")

    def test_capability_and_profile_errors_do_not_launch(self):
        cases = (
            (position(INITIAL[:48]), profile(), "unsupported_board_size"),
            (position("#" + INITIAL[1:]), profile(), "unsupported_walls"),
            (position(victory=Victory.LEAST), profile(), "unsupported_victory"),
            (position("BW" + "." * 62), profile(), "outside_eval_domain"),
            (position(), resolve_profile(EngineId.EX, DifficultyId.EASY), "unsupported_engine"),
            (position(), profile(search_mode="other"), "unsupported_search_mode"),
            (position(), profile(DifficultyId.VERY_HARD, book_enabled=False), "unsupported_book_policy"),
            (position(), profile(DifficultyId.MASTER, book_accuracy=True), "unsupported_book_policy"),
            (position(), profile(DifficultyId.MASTER, level=18), "unsupported_level"),
            (position(), profile(level=True), "unsupported_level"),
            (position(), profile(budget_ms=-1), "invalid_budget"),
        )
        with patch.object(native, "_start_bridge") as launch:
            for board, setting, status in cases:
                with self.subTest(status=status):
                    self.assertEqual(native.native_capability(board, setting), status)
                    result = native.search_native(board, setting)
                    self.assertEqual((result.status, result.candidates, result.score), (status, (), None))
            score_policy = {"scoring_id": "actual_discs"}
            self.assertEqual(native.native_capability(position(), profile(), **score_policy), "unsupported_scoring")
            self.assertEqual(native.search_native(position(), profile(), **score_policy).status, "unsupported_scoring")
            for difficulty in DifficultyId:
                self.assertIsNone(native.native_capability(position(), profile(difficulty), bridge_path=__file__))
            self.assertEqual(native.search_native(position(), profile(budget_ms=0)).status, "timeout")
            launch.assert_not_called()

    def test_terminal_distinguishes_official_and_actual_disc_difference_without_bridge(self):
        with patch.object(native, "_start_bridge") as launch:
            # Every ray from the empty corner contains only black or empty cells.
            board = "..BBBBBB" "..BBBBBB" "BBBBWWWW" "BBBBBWWW" "BBWBBBWW" "BBWWBBBW" "BBWWWBBB" "BBWWWWBB"
            self.assertEqual((board.count("B"), board.count("W"), board.count(".")), (40, 20, 4))
            for cells, color, official, actual in ((board, Cell.BLACK, 24, 20),
                                                   (board, Cell.WHITE, -24, -20),
                                                   ("." * 64, Cell.BLACK, 0, 0)):
                for scoring_id, score in ((None, official), ("egaroucid_discs", official), ("actual_discs", actual)):
                    result = native.search_native(position(cells, side=color), profile(DifficultyId.MASTER),
                                                  scoring_id=scoring_id)
                    self.assertEqual((result.status, result.candidates, result.source), ("complete", (), "rules"))
                    self.assertEqual((result.score, result.perspective, result.bound), (score, color, "exact"))
                    self.assertEqual(result.scoring_id, scoring_id or "egaroucid_discs")
            with self.assert_runtime() as runtime:
                terminal = position(board)
                request = SearchRequest(SearchKind.ANALYSIS, "terminal", 0, 0, terminal, profile(), 0, Cell.BLACK)
                runtime.submit(request)
                reply = wait_for_runtime_reply(runtime, request)
                self.assertEqual((reply.result.score, reply.result.scoring_id), (24, "egaroucid_discs"))
                self.assertEqual((reply.terminal.counts.black, reply.terminal.counts.white), (40, 20))
                unsupported = replace(request, scoring_id="ex_pt_v2_most", job_id="unsupported")
                runtime.submit(unsupported)
                reply = wait_for_runtime_reply(runtime, unsupported)
                self.assertEqual(reply.status, "unsupported_scoring")
                self.assertIsNone(reply.result.score)
            launch.assert_not_called()

    @contextmanager
    def assert_runtime(self, bridge_path=None):
        runtime = SearchRuntime(bridge_path=bridge_path)
        try:
            yield runtime
        finally:
            runtime.close()
            self.assertTrue(runtime.wait_closed(5))

    def test_concrete_startup_failures(self):
        with TemporaryDirectory() as folder:
            missing = Path(folder) / "missing.exe"
            self.assertEqual(native.native_capability(position(), profile(), bridge_path=missing), "bridge_missing")
            self.assertEqual(native.search_native(position(), profile(), bridge_path=missing).status, "bridge_missing")
        for error, status in ((OSError("bad executable"), "launch_failed"), (OSError("wrong CPU"), "cpu_unsupported")):
            if status == "cpu_unsupported":
                error.winerror = 216
            with self.subTest(status=status), patch.object(native.subprocess, "Popen", side_effect=error):
                self.assertEqual(native.search_native(position(), profile()).status, status)
        cases = (
            (READY | {"protocol": 1}, "protocol_error"),
            (READY | {"protocol": True}, "protocol_error"),
            (READY | {"engine_version": "other"}, "engine_version_mismatch"),
            (READY | {"levels": [3, 18]}, "unsupported_level"),
            ({"event": "error", "job_id": None, "code": "eval_initialization_failed"}, "eval_initialization_failed"),
        )
        for hello, status in cases:
            with self.subTest(status=status), self.bridge(hello=hello):
                self.assertEqual(native.search_native(position(), profile(budget_ms=500)).status, status)
        with self.bridge(hello=None, stay_open=True), patch.object(native, "_STARTUP_TIMEOUT", 0.1):
            self.assertEqual(native.search_native(position(), profile(budget_ms=500)).status, "startup_timeout")
        with self.bridge(book_error=True):
            self.assertEqual(native.search_native(position(), profile(DifficultyId.MASTER)).status,
                             "book_initialization_failed")

    def test_cold_initialization_is_charged_to_the_job_deadline(self):
        with self.bridge(STARTED, COMPLETED, DONE, startup_delay=0.3, stay_open=True):
            self.assertEqual(native.search_native(position(), profile()).status, "timeout")

    def test_lightweight_installation_and_changed_assets_with_warm_runtime(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            lock, _ = self.pinned_files(root)
            exe = root / "test.exe"
            exe.touch()
            with patch.object(native, "_ASSET_LOCK_PATH", lock), patch.object(native, "_start_bridge") as start:
                self.assertIsNone(native.check_native_installation(exe))
                start.assert_not_called()
            with (patch.object(native, "_ASSET_LOCK_PATH", lock), self.bridge(verify=True) as children,
                  self.assert_runtime(exe) as runtime):
                position_ex = resolve_profile("ex", "normal")
                self.assertIsNone(runtime.prepare_native(native_request(position(), position_ex)))
                self.assertEqual(children, [])
                self.assertIsNone(wait_for_native(runtime, native_request(position(), profile())))
                self.assertIsNotNone(runtime.native_asset_id(profile()))
                self.assertIsNone(runtime.native_asset_id(profile(DifficultyId.MASTER)))
                relative, _ = native._BASE_ASSETS[1]
                asset = root / relative
                replacement = asset.with_suffix(".replace")
                replacement.write_bytes(b"!" * asset.stat().st_size)
                replacement.replace(asset)
                self.assertIsNone(runtime.native_asset_id(profile()))

    def test_preparation_uses_search_priority_and_transfers_compatible_inflight_work(self):
        board, setting = position(), profile(DifficultyId.NORMAL)
        full = native_request(board, setting, SearchKind.FULL_ANALYSIS)
        current = native_request(board, setting)
        game = native_request(board, setting, SearchKind.GAME, "match")
        queued = native_request(board, resolve_profile("ex", "normal"), SearchKind.FULL_ANALYSIS, "other-study")
        warmed, warming, release = Event(), Event(), Event()
        events = []

        def warm(_profile, cancelled):
            events.append("warm")
            warming.set()
            if not release.wait(3) or cancelled():
                return "cancelled"
            warmed.set()
            return None

        def execute(request, *_args):
            events.append(request)
            return SearchReply(request, "complete")

        with self.assert_runtime(BRIDGE) as runtime:
            with (patch.object(runtime, "native_profile_status", return_value=None),
                  patch.object(runtime._native, "warm", side_effect=warm),
                  patch.object(runtime._native, "ready_for", side_effect=lambda _: warmed.is_set()),
                  patch("reversi_ex.ai.runtime._guarded_search", side_effect=execute),
                  patch.object(runtime, "_run_ex", side_effect=lambda job, _: execute(job.request))):
                self.assertEqual(runtime.prepare_native(full), "native_preparing")
                self.assertTrue(warming.wait(3))
                self.assertEqual(runtime.prepare_native(current), "native_preparing")
                self.assertEqual(runtime.prepare_native(game), "native_preparing")
                runtime.submit(queued)
                runtime.cancel(full)
                release.set()
                self.assertIsNone(wait_for_native(runtime, game))
                self.assertIsNone(runtime.prepare_native(current))
                runtime.submit(current)
                self.assertIsNone(runtime.poll(current))
                runtime.submit(game)
                for request in (game, current, queued):
                    self.assertEqual(wait_for_runtime_reply(runtime, request).status, "complete")
                self.assertEqual(events, ["warm", game, current, queued])

    def test_verified_book_warm_supersedes_a_failure_for_a_book_off_reservation(self):
        board = position()
        book_off = profile(DifficultyId.NORMAL)
        failed = native_request(board, book_off)
        incompatible = native_request(board, profile(DifficultyId.HARD), owner="other-study")
        book_on = native_request(board, profile(DifficultyId.MASTER), SearchKind.FULL_ANALYSIS)
        high = native_request(board, book_off, SearchKind.GAME, "match")
        queued = native_request(board, resolve_profile("ex", "normal"))

        for claim in (True, False):
            with self.subTest(claim=claim), TemporaryDirectory() as folder:
                root = Path(folder)
                lock, _ = self.pinned_files(root)
                exe = root / "test.exe"
                exe.touch()
                hello = READY | {"levels": [6, 18]}
                with (patch.object(native, "_ASSET_LOCK_PATH", lock), self.bridge(verify=True, hello=hello) as children,
                      self.assert_runtime(exe) as runtime):
                    real_warm = runtime._native.warm
                    lower_started = Event()
                    order = []

                    def execute(request, *_):
                        order.append(request)
                        if request == queued:
                            lower_started.set()
                        if request == high:
                            self.assertIsNone(children[0].poll())
                        elif not claim:
                            self.assertIsNotNone(children[0].poll())
                        return SearchReply(request, "complete")

                    with (patch.object(runtime._native, "warm", side_effect=["startup_timeout", "unsupported_level"])
                          as warm,
                          patch("reversi_ex.ai.runtime._guarded_search", side_effect=execute),
                          patch.object(runtime, "_run_ex", side_effect=lambda job, _: execute(job.request))):
                        self.assertEqual(wait_for_native(runtime, failed), "startup_timeout")
                        self.assertEqual(wait_for_native(runtime, incompatible), "unsupported_level")
                        warm.side_effect = real_warm
                        self.assertIsNone(wait_for_native(runtime, book_on))
                        self.assertIsNotNone(runtime.native_asset_id(book_off))
                        with runtime._condition:
                            self.assertIsNone(runtime.prepare_native(high))
                            self.assertEqual(runtime.prepare_native(incompatible), "unsupported_level")
                            runtime.cancel(book_on)
                            self.assertTrue(runtime.submit(queued))
                        self.assertFalse(lower_started.wait(0.05))
                        self.assertIsNone(children[0].poll())
                        if claim:
                            self.assertTrue(runtime.submit(high))
                            self.assertEqual(wait_for_runtime_reply(runtime, high).status, "complete")
                        else:
                            runtime.cancel(high)
                        self.assertEqual(wait_for_runtime_reply(runtime, queued).status, "complete")
                        self.assertEqual(order, [high, queued] if claim else [queued])
                        self.assertEqual(warm.call_count, 3)
                        if not claim:
                            warm.side_effect = ["launch_failed"]
                            self.assertEqual(wait_for_native(runtime, high), "launch_failed")
                            self.assertEqual(warm.call_count, 4)

    def test_game_reservation_waits_for_an_inflight_compatible_native_warm(self):
        board = position()
        move = legal_moves(board)[0].coordinate
        for game_level, analysis_level, warm_failure in (
            (DifficultyId.NORMAL, DifficultyId.MASTER, None),
            (DifficultyId.NORMAL, DifficultyId.MASTER, "book_initialization_failed"),
            (DifficultyId.MASTER, DifficultyId.NORMAL, None),
        ):
            with self.subTest(game=game_level, analysis=analysis_level, failure=warm_failure):
                settings = MatchSettings(
                    black=AiSeatConfig.choose("egaroucid", game_level), white=None,
                    analysis=AnalysisConfig.choose("egaroucid", analysis_level, visible=True),
                )
                game = GameSession.start(board, settings=settings)
                game_profile = settings.black.profile
                analysis_profile = settings.analysis.profile
                compatible = not game_profile.book_enabled or analysis_profile.book_enabled
                fail_first, successor_started, finish_successor = Event(), Event(), Event()
                successor_ready, analysis_dispatched = Event(), Event()
                warmed_profiles = []
                dispatched = []

                def warm(asked, cancelled):
                    warmed_profiles.append(asked)
                    if len(warmed_profiles) == 1:
                        fail_first.wait(3)
                        return "startup_timeout"
                    successor_started.set()
                    if not wait_until(lambda: finish_successor.is_set() or cancelled(), timeout=3) or cancelled():
                        return "cancelled"
                    if warm_failure is None:
                        successor_ready.set()
                    return warm_failure

                def ready(asked):
                    return (successor_ready.is_set()
                            and (not asked.book_enabled or analysis_profile.book_enabled))

                def execute(request, *_):
                    dispatched.append(request.kind)
                    if request.kind is SearchKind.ANALYSIS:
                        analysis_dispatched.set()
                    result = EngineResult(
                        (Candidate(move, 0),), "egaroucid_disc_difference", board.side_to_move,
                        "egaroucid_discs", "search", "complete", 1, score=0,
                    )
                    return SearchReply(request, "complete", result)

                with (self.assert_runtime(Path(__file__)) as runtime,
                      patch.object(runtime._native, "warm", side_effect=warm),
                      patch.object(runtime._native, "ready_for", side_effect=ready),
                      patch("reversi_ex.ai.runtime._guarded_search", side_effect=execute)):
                    game.update(runtime)
                    high = game.ai_reply.request
                    self.assertEqual(game.ai_reply.status, "native_preparing")
                    fail_first.set()
                    self.assertTrue(successor_started.wait(3))
                    for _ in range(2):
                        game.update(runtime)
                        self.assertEqual(game.ai_reply.request, high)
                        self.assertEqual(game.ai_reply.status, "native_preparing" if compatible else "startup_timeout")
                    finish_successor.set()

                    if warm_failure is None:
                        self.assertTrue(wait_until(lambda: game.request_analysis(runtime) is not None))
                        if compatible:
                            self.assertFalse(analysis_dispatched.wait(0.05))
                            self.assertEqual(dispatched, [])
                            self.assertTrue(wait_until(lambda: game.update(runtime)))
                            self.assertEqual(game.latest.last_move.move.coordinate, move)
                            self.assertEqual(dispatched[0], SearchKind.GAME)
                        else:
                            self.assertTrue(wait_until(
                                lambda: game.update(runtime) or game.analysis_reply is not None,
                            ))
                            self.assertEqual(dispatched, [SearchKind.ANALYSIS])
                    else:
                        def failures_reported():
                            game.update(runtime)
                            return (game.ai_reply.status == "startup_timeout"
                                    and game.analysis_reply is not None
                                    and game.analysis_reply.status == warm_failure)

                        self.assertTrue(wait_until(failures_reported))
                        self.assertEqual(dispatched, [])

                    if not compatible or warm_failure is not None:
                        self.assertEqual(game.ai_reply.status, "startup_timeout")
                        self.assertIsNone(game.latest.last_move)
                    self.assertEqual(warmed_profiles, [game_profile, analysis_profile])

    def test_ex_replacement_preempts_stale_current_preparation(self):
        board = position()
        current = native_request(board, profile(DifficultyId.VERY_HARD))
        replacement = native_request(board, resolve_profile("ex", "very_hard"))
        warming, reaped = Event(), Event()

        def warm(_profile, cancelled):
            warming.set()
            if wait_until(cancelled, timeout=2):
                reaped.set()
            return "cancelled"

        def execute(job, _):
            self.assertTrue(reaped.is_set())
            return SearchReply(job.request, "complete")

        with self.assert_runtime(BRIDGE) as runtime:
            with (patch.object(runtime, "native_profile_status", return_value=None),
                  patch.object(runtime._native, "warm", side_effect=warm),
                  patch.object(runtime, "_run_ex", side_effect=execute)):
                self.assertEqual(runtime.prepare_native(current), "native_preparing")
                self.assertTrue(warming.wait(3))
                runtime.submit(replacement)
                self.assertEqual(wait_for_runtime_reply(runtime, replacement).status, "complete")
                self.assertIsNone(runtime.poll(current))

    def test_ready_native_search_queued_behind_ex_can_stop_or_reprepare(self):
        board = position()
        current = native_request(board, profile(DifficultyId.NORMAL))
        game = native_request(board, resolve_profile("ex", "normal"), SearchKind.GAME, "match")
        for stop in (False, True):
            with self.subTest(stop=stop), self.assert_runtime(BRIDGE) as runtime:
                ready, game_started, finish_game = Event(), Event(), Event()

                def warm(_profile, _cancelled):
                    ready.set()

                def execute_game(job, _):
                    self.assertFalse(ready.is_set())
                    game_started.set()
                    finish_game.wait(2)
                    return SearchReply(job.request, "complete")

                def execute_native(request, *_):
                    self.assertTrue(ready.is_set())
                    return SearchReply(request, "complete")

                with (patch.object(runtime, "native_profile_status", return_value=None),
                      patch.object(runtime._native, "warm", side_effect=warm) as measure_warm,
                      patch.object(runtime._native, "ready_for", side_effect=lambda _: ready.is_set()),
                      patch.object(runtime._native, "close", side_effect=ready.clear),
                      patch.object(runtime, "_run_ex", side_effect=execute_game),
                      patch("reversi_ex.ai.runtime._guarded_search", side_effect=execute_native)):
                    self.assertIsNone(wait_for_native(runtime, current))
                    with runtime._condition:
                        runtime.submit(current)
                        runtime.submit(game)
                    self.assertTrue(game_started.wait(3))
                    if stop:
                        runtime.stop_analysis(current)
                        self.assertEqual(wait_for_runtime_reply(runtime, current).status, "cancelled")
                    finish_game.set()
                    self.assertEqual(wait_for_runtime_reply(runtime, game).status, "complete")
                    if not stop:
                        self.assertEqual(wait_for_runtime_reply(runtime, current).status, "complete")
                    self.assertEqual(measure_warm.call_count, 1 if stop else 2)

    def test_explicit_stop_retains_native_progress_and_invalidation_discards(self):
        setting = profile(DifficultyId.MASTER, budget_ms=2000, book_enabled=False, book_accuracy=None)
        effective = MASTER | {"book": False, "book_accuracy": None}
        request = SearchRequest(SearchKind.ANALYSIS, "study", 0, 0, position(), setting, 0, Cell.BLACK)
        validate = native._completed_result
        for stop in (True, False):
            with self.subTest(stop=stop):
                completed = Event()

                def checkpoint(*args):
                    result = validate(*args)
                    completed.set()
                    return result

                with (self.bridge(STARTED | {"profile": effective}, COMPLETED | {"profile": effective},
                                  stay_open=True) as children,
                      patch.object(native, "_completed_result", side_effect=checkpoint), self.assert_runtime() as runtime):
                    runtime.submit(request)
                    self.assertTrue(completed.wait(3))
                    if stop:
                        runtime.stop_analysis(request)
                        reply = wait_for_runtime_reply(runtime, request)
                        self.assertEqual((reply.status, reply.result.score, reply.result.source), ("partial", 5, "search"))
                    else:
                        runtime.cancel(request)
                    deadline = monotonic() + 1
                    while children[0].poll() is None and monotonic() < deadline:
                        sleep(0.005)
                    self.assertIsNotNone(children[0].poll())
                    self.assertIsNone(runtime.poll(request))

    def test_wrong_job_order_profile_legality_and_candidate_comparability_are_rejected(self):
        bad_candidates = (
            LISTING[:-1],
            [ROOT] * 4,
            [ROOT, candidate("c4", 4, depth=2), *LISTING[2:]],
            [ROOT, candidate("c4", 6), *LISTING[2:]],
            [ROOT | {"pv": [{"move": "d3", "source": "tt"}]}, *LISTING[1:]],
            [ROOT | {"pv": [{"move": "a1", "source": "search"}]}, *LISTING[1:]],
        )
        cases = (
            (COMPLETED, DONE),
            (STARTED, DONE),
            (STARTED, COMPLETED | {"job_id": "previous"}, DONE),
            (STARTED, COMPLETED | {"score": ROOT["score"] | {"value": False}}, DONE),
            (STARTED, COMPLETED | {"score": ROOT["score"] | {"source": "book"}}, DONE),
            (STARTED, COMPLETED | {"score": ROOT["score"] | {"bound": "exact"}}, DONE),
            (STARTED, COMPLETED | {"profile": LEVEL | {"book": 0}}, DONE),
            (STARTED, COMPLETED | {"after_turn": "B"}, DONE),
            (STARTED, COMPLETED | {"after_board": INITIAL}, DONE),
            (STARTED, COMPLETED, DONE | {"job_id": "previous"}),
            (STARTED, ["not", "an", "object"]),
            *((STARTED, COMPLETED | {"candidates": candidates}, DONE) for candidates in bad_candidates),
        )
        for events in cases:
            with self.subTest(events=events), self.bridge(*events):
                result = native.search_native(position(), profile(budget_ms=500))
                self.assertEqual((result.status, result.candidates), ("protocol_error", ()))

    def test_search_timeout_keeps_only_completed_same_job_results_and_reaps(self):
        setting = profile(budget_ms=250)
        with self.bridge(STARTED, COMPLETED, delay=1, stay_open=True) as children:
            start = monotonic()
            result = native.search_native(position(), setting)
            elapsed = monotonic() - start
        self.assertEqual((result.status, result.candidates), ("timeout", ()))
        self.assertLess(elapsed, 1)
        self.assertNotEqual(children[0].returncode, 0)

        with self.bridge(STARTED, ROOT_ONLY, stay_open=True):
            result = native.search_native(position(), setting)
        self.assertEqual((result.status, result.completeness, result.source), ("timeout", "level_1", "search"))
        self.assertFalse(result.all_candidates)
        self.assertEqual((result.candidates[0].move, result.score, result.depth), ((3, 2), 5, 1))

        with self.bridge(STARTED, ROOT_ONLY):
            result = native.search_native(position(), profile(budget_ms=500))
        self.assertEqual((result.status, result.candidates), ("bridge_exited", ()))

    def test_normal_preliminary_result_can_survive_timeout_but_cannot_complete_level_six(self):
        setting = profile(DifficultyId.NORMAL, budget_ms=400)
        normal = LEVEL | {"level": 6}
        started = STARTED | {"profile": normal}
        preliminary = COMPLETED | {"profile": normal, "preliminary": True}
        with self.bridge(started, preliminary, DONE | {"status": "timeout"}):
            result = native.search_native(position(), setting)
        self.assertEqual((result.status, result.depth, result.preliminary, result.all_candidates),
                         ("timeout", 1, True, True))
        self.assertEqual(result.completeness, "level_6_presearch")
        self.assertFalse(result.completes_profile(setting))
        with self.bridge(started, preliminary, DONE):
            self.assertEqual(native.search_native(position(), setting).status, "protocol_error")
        with self.bridge(started, preliminary | {"candidates": [ROOT], "all_candidates": False}, DONE):
            self.assertEqual(native.search_native(position(), setting).status, "protocol_error")
        target = COMPLETED | {"profile": normal, "depth": 6,
                              "candidates": [item | {"depth": 6} for item in LISTING]}
        with self.bridge(started, preliminary, target, DONE):
            result = native.search_native(position(), setting)
        self.assertEqual((result.status, result.depth, result.preliminary), ("complete", 6, False))
        self.assertTrue(result.completes_profile(setting))

    def test_master_retains_latest_complete_comparison_and_cancel_discards_it(self):
        setting = profile(DifficultyId.MASTER, budget_ms=500)
        started = STARTED | {"profile": MASTER}
        first = COMPLETED | {"profile": MASTER}
        second = first | {"depth": 4, "candidates": [item | {"depth": 4} for item in LISTING]}
        timeout = DONE | {"status": "timeout"}
        with self.bridge(started, first, second, timeout):
            result = native.search_native(position(), setting)
        self.assertEqual((result.status, result.search_mode, result.level, result.comparison_depth),
                         ("timeout", "time_iterative", None, 4))
        self.assertTrue(result.all_candidates)
        self.assertEqual(result.book_accuracy, 0)
        with self.bridge(started, second, first, timeout):
            self.assertEqual(native.search_native(position(), setting).status, "protocol_error")

        with self.bridge(started, first, stay_open=True):
            with patch.object(native, "_completed_result", wraps=native._completed_result) as checkpoint:
                result = native.search_native(position(), setting, cancelled=lambda: checkpoint.called)
        self.assertEqual((result.status, result.candidates), ("cancelled", ()))

        with self.bridge(STARTED, COMPLETED, DONE):
            result = native.search_native(position(), profile(budget_ms=500))
        self.assertEqual((result.status, result.completeness), ("complete", "level_1"))
        self.assertIsNone(result.asset_id)

    def test_tt_continuation_replays_a_forced_pass(self):
        board = position("BBWWWWW.BBBWWBBBBWWBWBBBBBWBBBBBBWWWBWBBBBWWBWBBBBBWWWB.WWWWWWB.",
                         side=Cell.WHITE)
        after, _ = apply_move(board, (7, 0))
        self.assertIs(resolve_turn(after).passed, Cell.BLACK)
        payload = candidate("h1", 8, depth=2) | {
            "pv": [{"move": "h1", "source": "search"}, {"move": "h7", "source": "tt"}],
        }
        result = native._candidate(payload, board, profile(DifficultyId.EASY))
        self.assertEqual(result.pv, ((7, 0), (7, 6)))
        self.assertEqual(result.pv_sources, ("search", "tt"))
        payload["pv"][1]["move"] = "a1"
        with self.assertRaises(native._BridgeFailure):
            native._candidate(payload, board, profile(DifficultyId.EASY))


class NativeSelectionTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(native, "_NATIVE_DIR", root))
        self.enterContext(temporary_env("REVERSI_EX_FORCE_GENERIC", "0"))
        self.build = root / "build"
        self.build.mkdir()
        self.generic = self.build / native._GENERIC_EXE
        self.avx2 = self.build / native._AVX2_EXE
        self.generic.touch()

    def test_auto_selects_only_an_available_and_supported_avx2_build(self):
        with patch.object(native, "_supports_avx2", return_value=True) as supports:
            self.assertEqual(native.select_native_bridge(), self.generic)
            supports.assert_not_called()
            self.avx2.touch()
            self.assertEqual(native.select_native_bridge(), self.avx2)
            supports.assert_called_once_with(self.build)
            supports.reset_mock()
            with temporary_env("REVERSI_EX_FORCE_GENERIC", "1"):
                self.assertEqual(native.select_native_bridge(), self.generic)
            supports.assert_not_called()

    def test_simulated_unsupported_cpu_uses_generic_and_cannot_launch_avx2(self):
        self.avx2.touch()
        with patch.object(native, "_supports_avx2", return_value=False), patch.object(native.subprocess, "Popen") as launch:
            self.assertEqual(native.select_native_bridge(), self.generic)
            self.assertEqual(native.native_capability(position(), profile(), bridge_path=self.avx2), "cpu_unsupported")
            result = native.search_native(position(), profile(), bridge_path=self.avx2)
            self.assertEqual((result.status, result.candidates), ("cpu_unsupported", ()))
            launch.assert_not_called()

    def test_probe_requires_exact_success_and_fails_closed(self):
        self.avx2.touch()
        self.addCleanup(native._cpu_support.pop, self.build, None)
        good = b"egaroucid-avx2-supported\r\n"
        probes = ((0, good, True), (1, good, False), (0, b'{"event":"ready"}\r\n', False))
        with (
            patch.object(native.sys, "platform", "win32"),
            patch.object(native.subprocess, "CREATE_NO_WINDOW", 0, create=True),
            patch.object(native.subprocess, "Popen") as launch,
        ):
            process = launch.return_value.__enter__.return_value
            for code, stdout, supported in probes:
                with self.subTest(code=code, stdout=stdout):
                    native._cpu_support.pop(self.build, None)
                    process.poll.return_value = process.returncode = code
                    process.stdout = BytesIO(stdout)
                    self.assertEqual(native.select_native_bridge(), self.avx2 if supported else self.generic)
                    self.assertEqual(launch.call_args.args[0], [self.generic, "--supports-avx2"])
            native._cpu_support.pop(self.build, None)
            process.poll.return_value = None
            with self.assertRaisesRegex(native._BridgeFailure, "cancelled"):
                native.select_native_bridge(cancelled=lambda: True)
            process.kill.assert_called_once()
            process.wait.assert_called_once()
            self.assertNotIn(self.build, native._cpu_support)
            self.assertFalse(native._supports_avx2(self.build, timeout=0))
            launch.side_effect = FileNotFoundError()
            self.assertEqual(native.select_native_bridge(), self.generic)


@unittest.skipUnless(os.environ.get("REVERSI_EX_NATIVE_BRIDGE_TEST") == "1", "needs the pinned bridge builds")
class PinnedBridgeTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(native, "_NATIVE_DIR", BUILD.parent))

    def test_real_research_ui_reaps_cold_and_ready_unclaimed_native_preparation(self):
        import pygame
        from reversi_ex.presentation.research import ResearchPanel

        start = native._start_bridge
        for action in ("cold_escape", "ready_escape", "profile_change", "view_close", "runtime_close"):
            with self.subTest(action=action), TemporaryDirectory() as directory:
                study = parse_standard_transcript("f5d6")
                runtime = SearchRuntime(bridge_path=BRIDGE)
                children = []
                launched = Event()

                def launch(path):
                    child = start(path)
                    children.append(child)
                    launched.set()
                    return child

                try:
                    with patch.object(native, "_start_bridge", side_effect=launch):
                        study.set_analysis_config(AnalysisConfig.choose("ex", "very_easy", visible=True))
                        panel = ResearchPanel(study, runtime, save_dir=Path(directory))
                        panel.update()
                        self.assertTrue(wait_until(lambda: (panel.update(), panel.analysis.current_reply)[1]))
                        self.assertEqual(children, [])
                        setting = profile(DifficultyId.VERY_HARD)
                        study.set_analysis_config(AnalysisConfig(setting, visible=True))
                        panel.update()
                        self.assertTrue(panel.analysis.current_preparing)
                        self.assertTrue(launched.wait(3))
                        if action != "cold_escape":
                            self.assertTrue(wait_until(lambda: runtime._native.ready_for(setting)))
                        started = monotonic()
                        if action in ("cold_escape", "ready_escape"):
                            self.assertTrue(panel.handle(pygame.event.Event(pygame.KEYDOWN, key=pygame.K_ESCAPE, mod=0)))
                            self.assertEqual(panel.analysis.current_reply.status, "cancelled")
                        elif action == "profile_change":
                            panel.switch_analysis_to_ex()
                        elif action == "view_close":
                            panel.stop()
                        else:
                            runtime.close()
                        self.assertLess(monotonic() - started, 0.1)
                        self.assertTrue(wait_until(lambda: children[0].poll() is not None, timeout=0.5))
                        self.assertLess(monotonic() - started, 0.5)
                        if action == "ready_escape":
                            verified = runtime.native_asset_id(setting)
                            self.assertIsNotNone(verified)
                            panel.analysis.start_current()
                            self.assertTrue(wait_until(lambda: len(children) == 2))
                            self.assertNotEqual(children[0].pid, children[1].pid)
                            self.assertTrue(wait_until(lambda: runtime._native.ready_for(setting)))
                            self.assertEqual(runtime.native_asset_id(setting), verified)
                finally:
                    runtime.close()
                    self.assertTrue(runtime.wait_closed(5))

    def test_real_v3_level_eighteen_presearch_is_reusable_only_for_display(self):
        from reversi_ex.analysis import StudyAnalysis

        setting = profile(DifficultyId.VERY_HARD, book_enabled=False, book_accuracy=None)
        board = position(SLOW, side=Cell.WHITE)
        study = StudyDocument(board)
        study.set_analysis_config(AnalysisConfig(setting, visible=True))
        runtime = SearchRuntime(bridge_path=BRIDGE)
        analysis = StudyAnalysis(study, runtime)
        first_checkpoint = Event()
        validate = native._completed_result

        def checkpoint(*args):
            result = validate(*args)
            if result.preliminary:
                first_checkpoint.set()
            return result

        try:
            with patch.object(native, "_completed_result", side_effect=checkpoint):
                analysis.start_current()
                self.assertTrue(wait_until(lambda: (analysis.update(), first_checkpoint.is_set())[1]))
                analysis.stop_current()
                self.assertTrue(wait_until(lambda: (analysis.update(), not analysis.current_pending)[1]))
            entry = analysis.selected_evaluation()
            self.assertIsInstance(entry, NodeEvaluation)
            self.assertTrue(entry.result.all_candidates)
            self.assertTrue(entry.result.preliminary)
            self.assertEqual(entry.result.completeness, "level_18_presearch")
            analysis.start_full()
            self.assertEqual(analysis.progress, (0, 1))
            self.assertTrue(analysis.full_pending)
        finally:
            runtime.close()
            self.assertTrue(runtime.wait_closed(5))

    def test_real_runtime_warm_low_profiles_stop_and_restart(self):
        children = []
        start = native._start_bridge

        def launch(path):
            child = start(path)
            children.append(child)
            return child

        runtime = SearchRuntime(bridge_path=BRIDGE)
        try:
            with patch.object(native, "_start_bridge", side_effect=launch):
                self.assertIsNone(native.check_native_installation(BRIDGE))
                self.assertEqual(children, [])

                board = position()
                for difficulty in (DifficultyId.VERY_EASY, DifficultyId.EASY):
                    setting = profile(difficulty)
                    request = SearchRequest(SearchKind.GAME, "game", 0, 0, board, setting, 0, board.side_to_move)
                    self.assertIsNone(wait_for_native(runtime, request))
                    runtime.submit(request)
                    reply = wait_for_runtime_reply(runtime, request)
                    self.assertEqual((reply.status, reply.result.depth), ("complete", setting.level))
                self.assertEqual(len(children), 1)

                slow = position(SLOW, side=Cell.WHITE)
                setting = profile(DifficultyId.MASTER, book_enabled=False, book_accuracy=None)
                request = SearchRequest(SearchKind.ANALYSIS, "study", 0, 0, slow, setting, 0, slow.side_to_move)
                self.assertIsNone(wait_for_native(runtime, request))
                assets = runtime.native_asset_id(setting)
                checkpoint_ready = Event()
                validate = native._completed_result

                def checkpoint(*args):
                    result = validate(*args)
                    checkpoint_ready.set()
                    return result

                with patch.object(native, "_completed_result", side_effect=checkpoint):
                    runtime.submit(request)
                    self.assertTrue(checkpoint_ready.wait(3))
                    runtime.stop_analysis(request)
                    reply = wait_for_runtime_reply(runtime, request)
                self.assertEqual((reply.status, reply.result.asset_id), ("partial", assets))
                self.assertIsNotNone(children[0].poll())
                self.assertEqual(runtime.native_asset_id(setting), assets)
                self.assertIsNone(wait_for_native(runtime, native_request(slow, setting)))
                self.assertEqual(len(children), 2)
        finally:
            runtime.close()
            self.assertTrue(runtime.wait_closed(5))
        self.assertTrue(all(child.poll() is not None for child in children))

    def test_real_automatic_and_forced_generic_startup_and_candidates(self):
        supported = native._supports_avx2(BUILD)
        outcomes = []
        for force, expected in (("0", AVX2_BRIDGE if supported else BRIDGE), ("1", BRIDGE)):
            with self.subTest(force=force), temporary_env("REVERSI_EX_FORCE_GENERIC", force):
                self.assertEqual(native.select_native_bridge(), expected)
                with patch.object(native, "_start_bridge", wraps=native._start_bridge) as start:
                    self.assertIsNone(native.check_native_startup())
                    searches = (
                        (position(WHITE, side=Cell.WHITE), profile(DifficultyId.HARD, budget_ms=4000)),
                        (position(), profile(DifficultyId.VERY_HARD, budget_ms=4000)),
                    )
                    results = []
                    for board, setting in searches:
                        result = native.search_native(board, setting)
                        self.assertEqual((result.status, result.all_candidates), ("complete", True))
                        self.assertIsNotNone(result.asset_id)
                        results.append((result.asset_id, result.score, {
                            item.move: (item.score, item.source) for item in result.candidates
                        }))
                    outcomes.append(results)
                    self.assertEqual([call.args for call in start.call_args_list], [(expected,)] * 3)
        auto, generic = outcomes
        self.assertEqual(auto, generic)

    def test_real_six_profiles_and_book_provenance(self):
        board = position()
        legal = {move.coordinate for move in legal_moves(board)}
        asset_ids = {False: set(), True: set()}
        connection = native.NativeBridge()
        self.addCleanup(connection.close)
        for difficulty, depth in zip(DifficultyId, (1, 3, 6, 10, None, None), strict=True):
            with self.subTest(difficulty=difficulty):
                setting = profile(difficulty)
                self.assertIsNone(connection.warm(setting, lambda: False))
                result = native.search_native(board, setting, bridge=connection)
                self.assertEqual(result.status, "complete")
                self.assertEqual((result.search_mode, result.level, result.depth),
                                 (setting.search_mode, setting.level, depth))
                self.assertEqual({item.move for item in result.candidates}, legal)
                self.assertTrue(result.all_candidates)
                expected_source = "book" if setting.book_enabled else "search"
                self.assertEqual((result.source, result.bound), (expected_source, "unreported"))
                self.assertEqual((result.mpc_percent, result.perspective),
                                 (None if setting.book_enabled else 100, Cell.BLACK))
                self.assertEqual((result.value_kind, result.scoring_id),
                                 ("egaroucid_disc_difference", "egaroucid_discs"))
                self.assertRegex(result.asset_id, r"^sha256:[0-9a-f]{64}$")
                asset_ids[setting.book_enabled].add(result.asset_id)
                for item in result.candidates:
                    self.assertEqual((item.move, item.pv_sources[0]), (item.pv[0], expected_source))
                    self.assertEqual((item.source, item.depth), (expected_source, depth))
        self.assertEqual((len(asset_ids[False]), len(asset_ids[True])), (1, 1))
        self.assertTrue(asset_ids[False].isdisjoint(asset_ids[True]))

    def test_real_time_search_and_forced_pass(self):
        board = position(SLOW, side=Cell.WHITE)
        result = native.search_native(board, profile(DifficultyId.MASTER))
        self.assertEqual(result.status, "timeout")
        self.assertEqual((result.search_mode, result.source), ("time_iterative", "search"))
        self.assertGreater(result.comparison_depth, 1)
        self.assertTrue(result.all_candidates)
        self.assertRegex(result.asset_id, r"^sha256:[0-9a-f]{64}$")
        self.assertTrue(any("tt" in item.pv_sources for item in result.candidates))

        board = position(".B" + "W" * 62)
        self.assertEqual(legal_moves(board), ())
        connection = native.NativeBridge()
        self.addCleanup(connection.close)
        self.assertIsNone(connection.warm(profile(), lambda: False))
        result = native.search_native(board, profile(), bridge=connection)
        self.assertEqual((result.status, result.passed, result.perspective), ("complete", Cell.BLACK, Cell.BLACK))
        [item] = result.candidates
        self.assertEqual((item.move, item.score, result.score, result.bound), ((0, 0), -64, -64, "exact"))

    def test_real_missing_assets_are_reported(self):
        popen = subprocess.Popen
        with TemporaryDirectory() as folder:
            def launch(*args, **kwargs):
                return popen(*args, **(kwargs | {"cwd": folder}))

            with patch.object(native.subprocess, "Popen", side_effect=launch):
                result = native.search_native(position(), profile(budget_ms=1000), bridge_path=BRIDGE)
        self.assertEqual((result.status, result.candidates), ("hash_initialization_failed", ()))


class AutomaticBridgeRecoveryTest(unittest.TestCase):
    def test_auto_start_reaps_failed_avx2_and_prepares_generic_on_original_deadline(self):
        bridge = native.NativeBridge()
        self.addCleanup(bridge.close)
        optimized = Path("installation") / native._AVX2_EXE
        setting = profile(DifficultyId.NORMAL)
        generic = native._Connection(None, None, optimized.with_name(native._GENERIC_EXE),
                                     {"cpu_target": "Generic"}, None, ())
        with (patch.object(native, "_execution_path", return_value=optimized),
              patch.object(bridge, "_connect", side_effect=[native._BridgeFailure("launch_failed"), generic]) as start):
            self.assertIsNone(bridge.warm(setting, lambda: False))
            attempts = [call.args for call in start.call_args_list]
            self.assertEqual([attempt[0] for attempt in attempts], [optimized, generic.path])
            self.assertEqual(attempts[0][1:], attempts[1][1:])

    def test_asset_failure_is_preserved(self):
        bridge = native.NativeBridge()
        self.addCleanup(bridge.close)
        with (patch.object(native, "_execution_path", return_value=Path(native._AVX2_EXE)),
              patch.object(bridge, "_connect", side_effect=native._BridgeFailure("eval_initialization_failed")) as start):
            self.assertEqual(bridge.warm(profile(), lambda: False), "eval_initialization_failed")
            self.assertEqual(start.call_count, 1)
