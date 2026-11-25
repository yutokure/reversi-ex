"""Generic EX is checked against the independent domain rules and exact minimax."""

import json
import os
from dataclasses import replace
from functools import cache
from pathlib import Path
from random import Random
from shutil import which
from subprocess import run
import sys
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import Mock, patch

from reversi_ex.ai.bitboard import BitBoard
from reversi_ex.ai.ex_core import MidgameLine, MidgameSnapshot, NativeExCore
from reversi_ex.ai.profiles import ex_evaluation_asset, python_ex_profile, resolve_profile, set_ex_experiment
from reversi_ex.ai.result import CandidateRange
from reversi_ex.ai.runtime import SearchKind, SearchReply, SearchRequest, SearchRuntime, _NativeOrder
from reversi_ex.ai.search import SearchExperiment, SearchMetrics, search_ex
from reversi_ex.application.configuration import AiSeatConfig, MatchSettings
from reversi_ex.application.game import GameSession
from reversi_ex.domain import (
    Cell, Mode, Position, Victory, apply_move, count_discs, initial_position, legal_moves, resolve_turn,
)
from reversi_ex.storage.match_records import load_match, save_match

_ROOT = Path(__file__).resolve().parents[1]


def _position(rows, victory=Victory.MOST, side=Cell.BLACK):
    cells = dict(zip(".BW#", Cell))
    return Position.from_rows(([cells[character] for character in row] for row in rows),
                              side_to_move=side, victory=victory)


def _mask(indices):
    return sum(1 << index for index in indices)


def _absolute_margin(position, side):
    counts = count_discs(position)
    return counts.black - counts.white if side is Cell.BLACK else counts.white - counts.black


@cache
def _reference_utility(position, scoring):
    turn = resolve_turn(position)
    if turn.result is not None:
        margin = _absolute_margin(position, position.side_to_move)
        utility = -margin if position.victory is Victory.LEAST else margin
        return (utility > 0) - (utility < 0) if scoring == "wdl" else utility
    if turn.passed is not None:
        return -_reference_utility(turn.position, scoring)
    return max(-_reference_utility(apply_move(position, move.coordinate)[0], scoring)
               for move in legal_moves(position))


def _late_position(mode, width, height, empties, seed):
    position = initial_position(mode, width, height)
    random = Random(seed)
    while position.stones.count(Cell.EMPTY) - position.topology.wall_mask.count(1) > empties:
        turn = resolve_turn(position)
        if turn.result is not None:
            break
        move = random.choice(legal_moves(turn.position))
        position, _ = apply_move(turn.position, move.coordinate)
    return position


class GenericNativeCoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        library = os.environ.get("REVERSI_EX_NATIVE_CORE")
        if library:
            cls.library = Path(library).resolve()
            cls.core = NativeExCore(library)
            return
        compiler = which("g++")
        if not compiler or not sys.platform.startswith("linux"):
            raise unittest.SkipTest("Set REVERSI_EX_NATIVE_CORE to an explicitly built Generic library.")
        directory = Path(cls.enterClassContext(TemporaryDirectory()))
        library = directory / "libreversi_ex_core.so"
        run([compiler, "-std=c++20", "-O3", "-Wall", "-Wextra", "-Wpedantic", "-Werror", "-fPIC",
             "-shared", "-fvisibility=hidden", str(_ROOT / "native/ex_core/ex_core.cpp"), "-o", str(library)],
            check=True, timeout=60)
        cls.library = library
        cls.core = NativeExCore(library)

    def test_default_upper_profiles_use_native_midgame_for_both_candidate_ranges(self):
        self.assertTrue(self.core.has_midgame)
        position = initial_position(Mode.CORNER_WALLS, 7, 9, victory=Victory.LEAST)
        for level in ("very_hard", "master"):
            profile = resolve_profile("ex", level)
            reference = search_ex(position, python_ex_profile(profile), fixed_depth=3)
            with patch.dict(os.environ, {"REVERSI_EX_NATIVE_CORE": str(self.library)}):
                for scope in CandidateRange:
                    candidate = search_ex(position, profile, fixed_depth=3, candidate_range=scope)
                    self.assertEqual(candidate.backend, f"ex-native-{self.core.variant}-v2")
                    self.assertEqual((candidate.score, candidate.scoring_id), (reference.score, "ex_pt_v6_least"))
                    self.assertEqual(candidate.legal_count, len(legal_moves(position)))
                    if scope is CandidateRange.ALL_CANDIDATES:
                        self.assertEqual({item.move: item.score for item in candidate.candidates},
                                         {item.move: item.score for item in reference.candidates})
                    self.assertEqual(candidate.asset_id, ex_evaluation_asset(profile))

    def test_missing_midgame_core_uses_separate_python_fallback_scale(self):
        with patch("reversi_ex.ai.native_search.available_core", return_value=None):
            result = search_ex(initial_position(), resolve_profile("ex", "very_hard"), fixed_depth=1)
        self.assertEqual((result.backend, result.scoring_id, result.asset_id),
                         ("ex-python-fallback", "ex_pt_v3_most", "ex-v3-geometry-1"))

    def test_illegal_native_variations_are_never_published_as_completed(self):
        board = initial_position()
        first = legal_moves(board)[0].coordinate
        occupied = (3, 3)
        forged = MidgameLine(occupied, 8195, (occupied,), True, True, True)
        valid = MidgameLine(first, 3, (first,), False, False, True)
        illegal_pv = replace(valid, pv=(first, occupied))

        def run_candidate(line):
            def search(_position, *, on_snapshot, **_settings):
                if line is illegal_pv:
                    on_snapshot(monotonic(), MidgameSnapshot(1, None, 4, False, 3, (valid,), 4, 0, 0))
                on_snapshot(monotonic(), MidgameSnapshot(
                    len(line.pv), None, 4, line.solved, line.utility, (line,), 9, 0, 0,
                ))
                return "complete"

            core = Mock(variant="generic", has_midgame=True, search_midgame=search)
            with patch("reversi_ex.ai.native_search.available_core", return_value=core):
                return search_ex(board, resolve_profile("ex", "very_hard"), fixed_depth=2,
                                 candidate_range=CandidateRange.BEST_MOVE)

        self.assertEqual(run_candidate(forged).backend, "ex-python-fallback")
        retained = run_candidate(illegal_pv)
        self.assertEqual((retained.status, retained.depth, retained.candidates[0].pv), ("partial", 1, (first,)))

    def test_cancel_monitor_startup_counts_against_absolute_deadline(self):
        def delay_start(_thread):
            sleep(.030)

        with (patch("reversi_ex.ai.ex_core.Thread.start", autospec=True, side_effect=delay_start),
              patch.object(self.core, "_search", wraps=self.core._search) as search):
            status = self.core.search_midgame(
                initial_position(), deadline=monotonic() + .020, depth_limit=2, all_candidates=False,
                on_snapshot=lambda *_: self.fail("Expired search published a checkpoint."), cancelled=lambda: False,
            )
        self.assertEqual(status, "timeout")
        search.assert_not_called()

    def test_native_move_hints_reuse_only_the_same_match_and_settings(self):
        position = initial_position()
        profile = resolve_profile("ex", "very_hard")
        request = SearchRequest(SearchKind.GAME, "owner", 0, 0, position, profile, 0, Cell.BLACK)
        with patch.dict(os.environ, {"REVERSI_EX_NATIVE_CORE": str(self.library)}):
            result = search_ex(position, profile, fixed_depth=3, candidate_range=CandidateRange.BEST_MOVE)
        first, second = result.candidates[0].pv[:2]
        next_position, _ = apply_move(position, first)
        following = replace(request, position=next_position, color=next_position.side_to_move, position_revision=1)
        orders = _NativeOrder()
        orders.update(SearchReply(request, result.status, result))
        self.assertEqual(orders.preferred(request), first)
        self.assertEqual(orders.preferred(following), second)
        for invalid in (dict(document_id="other"), dict(settings_revision=1), dict(kind=SearchKind.ANALYSIS),
                        dict(profile=replace(profile, budget_ms=2200)), dict(scoring_id="actual_discs")):
            self.assertIsNone(orders.preferred(replace(following, **invalid)))

    def test_native_result_provenance_survives_match_save_and_replay(self):
        profile = replace(resolve_profile("ex", "master"), level=3)
        settings = MatchSettings(black=AiSeatConfig(profile), white=None)
        game = GameSession.start(settings=settings, animate=False)
        with patch.dict(os.environ, {"REVERSI_EX_NATIVE_CORE": str(self.library)}):
            runtime = SearchRuntime()
            try:
                deadline = monotonic() + 4
                while not game.events and monotonic() < deadline:
                    game.update(runtime)
                    sleep(0.005)
            finally:
                runtime.close()
                self.assertTrue(runtime.wait_closed(4))
        move = game.latest.last_move
        self.assertIsNotNone(move)
        self.assertEqual((move.search.engine_version, move.search.backend, move.search.asset_id),
                         (profile.engine_version, f"ex-native-{self.core.variant}-v2", ex_evaluation_asset(profile)))
        self.assertEqual(move.search.search_policy, "ex-v6-controller-1")
        self.assertEqual(move.search.search_revision, self.core.search_revision)
        self.assertEqual((move.search.source, move.search.depth, move.search.completeness, move.search.candidate_range),
                         ("search", 3, "estimated", "best_move"))
        with TemporaryDirectory() as directory:
            path = Path(directory) / "match.json"
            save_match(path, game)
            self.assertEqual(load_match(path).latest.last_move, move)
            legacy = json.loads(path.read_text())
            trace = legacy["events"][0]["search"]
            newer = ("search_revision", "search_policy", "source", "depth", "completeness", "candidate_range")
            for key in newer:
                del trace[key]
            path.write_text(json.dumps(legacy))
            self.assertEqual(load_match(path).latest.last_move.search,
                             replace(move.search, **dict.fromkeys(newer)))

    def test_native_midgame_cancels_between_completed_checkpoints(self):
        cancelled = Event()
        depths = []

        def receive(_when, snapshot):
            depths.append(snapshot.depth)
            cancelled.set()

        start = monotonic()
        status = self.core.search_midgame(
            initial_position(), deadline=start + 3, depth_limit=30, all_candidates=True,
            on_snapshot=receive, cancelled=cancelled.is_set,
        )
        self.assertEqual(status, "cancelled")
        self.assertEqual(depths, list(range(1, len(depths) + 1)))
        self.assertGreater(len(depths), 0)
        self.assertLess(monotonic() - start, 1.5)

    def assert_rule_parity(self, position):
        topology = position.topology
        python = BitBoard(position)
        for side in (Cell.BLACK, Cell.WHITE):
            domain = legal_moves(position, side)
            self.assertEqual(self.core.legal_bits(position, side),
                             _mask(topology.index_at(move.coordinate) for move in domain))
            self.assertEqual(self.core.legal_bits(position, side), python.legal(side))
            for move in domain[:24]:
                self.assertEqual(self.core.flip_bits(position, move.coordinate, side), _mask(move.flipped_indices))
                self.assertEqual(self.core.flip_bits(position, move.coordinate, side),
                                 python.flips(side, 1 << topology.index_at(move.coordinate)))
            legal = {move.coordinate for move in domain}
            illegal = next((topology.coordinates(index) for index in range(len(position.stones))
                            if topology.coordinates(index) not in legal), None)
            if illegal is not None:
                self.assertEqual(self.core.flip_bits(position, illegal, side), 0)

    def test_generic_legal_and_flips_across_word_boundaries(self):
        random = Random(60206)
        for width, height in ((4, 4), (8, 8), (7, 11), (31, 7), (33, 11), (63, 17), (64, 32), (64, 64)):
            for weights in ((5, 5, 5, 2), (15, 2, 2, 1)):
                with self.subTest(size=(width, height), density=weights):
                    rows = [random.choices(".BW#", weights=weights, k=width) for _ in range(height)]
                    self.assert_rule_parity(_position(rows))

    def test_full_width_rays_stop_at_walls_and_row_ends(self):
        rows = ["#" * 64 for _ in range(64)]
        rows[61] = "." + "W" * 62 + "B"
        position = _position(rows)
        first = 61 * 64
        self.assertEqual(self.core.legal_bits(position), 1 << first)
        self.assertEqual(self.core.flip_bits(position, (0, 61)), _mask(range(first + 1, first + 63)))
        rows[61] = "." + "W" * 30 + "#" + "W" * 31 + "B"
        self.assertEqual(self.core.legal_bits(_position(rows)), 0)
        self.assertEqual(self.core.legal_bits(_position(("......W", "B......", ".......", "......."))), 0)

    def assert_exact_parity(self, position, scoring):
        expected = _reference_utility(position, scoring)
        reply = self.core.solve_exact(position, budget_ms=2000, scoring=scoring)
        self.assertEqual(reply.status, "complete")
        real_score = -expected if scoring == "actual_discs" and position.victory is Victory.LEAST else expected
        self.assertEqual(reply.score, real_score)
        state = position
        for move in reply.pv:
            turn = resolve_turn(state)
            self.assertIsNone(turn.result)
            if move is None:
                self.assertIsNotNone(turn.passed)
                state = turn.position
            else:
                self.assertIsNone(turn.passed)
                state, _ = apply_move(state, move)
        self.assertIsNotNone(resolve_turn(state).result)
        margin = _absolute_margin(state, position.side_to_move)
        end_utility = -margin if position.victory is Victory.LEAST else margin
        self.assertEqual(reply.score, margin if scoring == "actual_discs" else (end_utility > 0) - (end_utility < 0))

    def test_exact_margin_wdl_and_pass_on_both_victory_rules(self):
        near_end = _late_position(Mode.NORMAL, 8, 8, 6, 765)
        rows = ["#" * 64 for _ in range(64)]
        rows[63] = "#" * 61 + ".BW"
        forced_pass = _position(rows)
        self.assertIs(resolve_turn(forced_pass).passed, Cell.BLACK)
        self.assertIsNone(self.core.solve_exact(forced_pass, budget_ms=1000).pv[0])
        terminal_with_space = _position(("B...", ".##.", "....", "...."))
        for position in (near_end, forced_pass, terminal_with_space):
            for rule in Victory:
                for scoring in ("actual_discs", "wdl"):
                    with self.subTest(size=position.topology.width, rule=rule, scoring=scoring):
                        self.assert_exact_parity(replace(position, victory=rule), scoring)
        _reference_utility.cache_clear()

    def test_product_endgame_proves_requested_scope_and_scale(self):
        profile = resolve_profile("ex", "very_hard")
        positions = (
            _position(("....", ".WB.", ".BW.", "....")),
            _position(("W...", "BWWW", ".BBW", "..BW")),
            _position((".WB#", "####", "###.", ".###"), side=Cell.WHITE),
            _position(("WW##", "#BB#", "####", "...."), side=Cell.WHITE),
            _position(("BW##", "####", "####", "...."), side=Cell.WHITE),
            _position(("#BW.#BW.", "########", "########", "########")),
        )
        with patch("reversi_ex.ai.native_search.available_core", return_value=self.core):
            for original in positions:
                for victory in Victory:
                    pos = replace(original, victory=victory)
                    turn = resolve_turn(pos)
                    for scoring in ("actual_discs", "wdl"):
                        sign = -1 if victory is Victory.LEAST and scoring == "actual_discs" else 1
                        expected = sign * _reference_utility(pos, scoring)
                        for scope in CandidateRange:
                            with self.subTest(board=pos.position_hash, scoring=scoring, scope=scope):
                                result = search_ex(pos, profile, scoring_id=scoring, candidate_range=scope)
                                self.assertEqual((result.score, result.scoring_id, result.completeness,
                                                  result.bound, result.passed, result.candidate_range),
                                                 (expected, scoring, "exact", "exact", turn.passed, scope))
                                self.assertEqual(result.backend, f"ex-native-{self.core.variant}-v2")
                                moves = legal_moves(turn.position)
                                self.assertEqual(result.legal_count, len(moves))
                                self.assertEqual(len(result.candidates), len(moves) if scope is
                                                 CandidateRange.ALL_CANDIDATES else min(len(moves), 1))
                                for line in result.candidates:
                                    child = apply_move(turn.position, line.move)[0]
                                    perspective = 1 if turn.passed else -1
                                    self.assertEqual(line.score, perspective * sign * _reference_utility(child, scoring))
                                    self.assertEqual((line.scoring_id, line.bound, line.completeness),
                                                     (scoring, "exact", "exact"))
        _reference_utility.cache_clear()

    def test_wdl_then_interrupted_margin_keeps_its_original_proof(self):
        from reversi_ex.ai.native_search import search_native_ex

        pos = _position(("W...", "BWWW", ".BBW", "..BW"))
        snapshots = []
        self.core.search_midgame(pos, deadline=monotonic() + 2, depth_limit=64,
                                 all_candidates=False, endgame_mode=3,
                                 on_snapshot=lambda _, snap: snapshots.append(snap))
        proof = snapshots[-1]
        self.assertTrue(proof.wdl)
        core = Mock(variant=self.core.variant, has_midgame=True, has_endgame_controller=True)

        def interrupt_margin(position, *, on_snapshot, **settings):
            on_snapshot(monotonic(), proof)
            return "timeout"

        core.search_midgame.side_effect = interrupt_margin
        with patch("reversi_ex.ai.native_search.available_core", return_value=core):
            result = search_native_ex(pos, deadline=monotonic() + 2, depth_limit=64, scope=CandidateRange.BEST_MOVE)
        self.assertEqual((result.value_kind, result.status, result.score, result.bound),
                         ("win_draw_loss", "timeout", _reference_utility(pos, "wdl"), "exact"))

    def test_unresolved_proof_retains_its_search_termination_reason(self):
        from reversi_ex.ai.native_search import search_native_ex

        position = initial_position()
        snapshots = []
        self.core.search_midgame(position, deadline=monotonic() + 2, depth_limit=1, all_candidates=True,
                                 on_snapshot=lambda _, snap: snapshots.append(snap))
        core = Mock(variant=self.core.variant, has_midgame=True, has_endgame_controller=True)
        for requested in ("wdl", "actual_discs"):
            for stop, expected in (("complete", "depth_limit"), ("timeout", "timeout"),
                                   ("cancelled", "cancelled"), ("node_limit", "node_limit")):
                def completed_iteration(_pos, *, on_snapshot, **_settings):
                    on_snapshot(monotonic(), snapshots[0])
                    return stop

                core.search_midgame.side_effect = completed_iteration
                with patch("reversi_ex.ai.native_search.available_core", return_value=core):
                    result = search_native_ex(position, deadline=monotonic() + 2, depth_limit=1,
                                              scope=CandidateRange.ALL_CANDIDATES, requested_scoring=requested,
                                              retain_completed_on_cancel=True)
                self.assertEqual((result.termination_reason, result.scoring_id, result.score, result.completeness),
                                 (expected, requested, None, "uncomputed"))
                self.assertEqual(result.status, "partial" if stop in ("cancelled", "node_limit") else "incomplete")
                self.assertEqual(len(result.candidates), 4)
                self.assertTrue(all(c.scoring_id == "ex_pt_v6_most" and c.depth == 1
                                    and c.completeness == "estimated" and c.pv for c in result.candidates))

    def test_wdl_node_limit_does_not_publish_unfinished_candidates(self):
        pos = _position(("W...", "BWWW", ".BBW", "..BW"))
        published = []
        status = self.core.search_midgame(pos, deadline=monotonic() + 2, depth_limit=64,
                                          all_candidates=True, endgame_mode=3, node_limit=1,
                                          on_snapshot=lambda _, snap: published.append(snap))
        self.assertEqual((status, published), ("node_limit", []))

    def test_interrupted_and_ineligible_search_do_not_report_a_certificate(self):
        board = initial_position(Mode.NORMAL)
        ineligible = self.core.solve_exact(board, budget_ms=1000)
        self.assertEqual(ineligible.status, "ineligible")
        board = initial_position(Mode.NORMAL, 4, 4)
        limited = self.core.solve_exact(board, budget_ms=1000, node_limit=1)
        self.assertEqual(limited.status, "node_limit")
        self.assertEqual(limited.nodes, 1)
        for result in (ineligible, limited):
            self.assertIsNone(result.score)
            self.assertEqual(result.pv, ())
        with self.assertRaises(ValueError):
            self.core.solve_exact(board, budget_ms=0)
        with self.assertRaises(ValueError):
            self.core.flip_bits(board, (-1, 4))

    def test_experimental_profile_uses_native_proofs_only_for_best_move(self):
        rows = ["#" * 64] * 63 + ["#BW.#BW.##W..#".ljust(64, "#")]
        profile = set_ex_experiment(resolve_profile("ex", "very_hard"), True)
        for victory in Victory:
            for side in Cell.BLACK, Cell.WHITE:
                position = _position(rows, victory, side)
                with (self.subTest(victory=victory, side=side),
                      patch("reversi_ex.ai.ex_core.available_core", return_value=self.core)):
                    expected = self.core.solve_exact(position, budget_ms=500)
                    best = search_ex(position, profile, candidate_range=CandidateRange.BEST_MOVE)
                    self.assertEqual((best.backend, best.score, best.value_kind),
                                     (expected.backend, expected.score, "exact_disc_difference"))
                    self.assertEqual(best.asset_id, ex_evaluation_asset(profile))
                    self.assertEqual(best.passed, Cell.WHITE if side is Cell.WHITE else None)
                    self.assertEqual(best.candidates[0].pv, tuple(move for move in expected.pv if move is not None))
                    self.assertTrue(best.pv_complete)
                    complete = search_ex(position, profile, candidate_range=CandidateRange.ALL_CANDIDATES)
                    self.assertEqual((complete.backend, complete.score, complete.legal_count),
                                     ("ex-python", best.score, 2))
                    self.assertEqual(len(complete.candidates), 2)

    def test_bad_or_missing_native_proofs_keep_python_results_and_checkpoints(self):
        position = _position(("#BW.#BW.", "########", "########", "########"))
        profile = python_ex_profile(resolve_profile("ex", "very_hard"))
        experiment = SearchExperiment(native_exact=True)
        purpose = CandidateRange.BEST_MOVE
        valid = self.core.solve_exact(position, budget_ms=500)
        for reply in (None, replace(valid, score=valid.score + 1), replace(valid, pv=(None,)),
                      replace(valid, status="timeout", score=None, pv=())):
            with self.subTest(reply=reply):
                core = Mock() if reply is not None else None
                if core is not None:
                    core.solve_exact.return_value = reply
                with patch("reversi_ex.ai.ex_core.available_core", return_value=core):
                    result = search_ex(position, profile, candidate_range=purpose, experiment=experiment)
                self.assertEqual((result.backend, result.value_kind, result.score),
                                 ("ex-python", "exact_disc_difference", valid.score))

        stopped = False

        def solve(*_args, **_kwargs):
            nonlocal stopped
            stopped = True
            return valid

        core = Mock(solve_exact=solve)
        metrics = SearchMetrics()
        with patch("reversi_ex.ai.ex_core.available_core", return_value=core):
            result = search_ex(position, profile, candidate_range=purpose, experiment=experiment,
                               cancelled=lambda: stopped, retain_completed_on_cancel=True, metrics=metrics)
        self.assertEqual((result.status, result.depth, result.backend), ("partial", 1, "ex-python"))
        self.assertEqual((metrics.native_attempts, metrics.native_solved), (1, 0))

    def test_resident_product_path_keeps_backends_and_scopes_distinct_on_a_root_pass(self):
        position = _position(("#BW.#BW.", "########", "########", "########"), Victory.LEAST, Cell.WHITE)
        profile = set_ex_experiment(resolve_profile("ex", "very_hard"), True)
        expected = self.core.solve_exact(position, budget_ms=500)
        with patch.dict(os.environ, {"REVERSI_EX_NATIVE_CORE": str(self.library)}):
            runtime = SearchRuntime()
            try:
                for kind, scope, backend in (
                    (SearchKind.GAME, CandidateRange.BEST_MOVE, expected.backend),
                    (SearchKind.ANALYSIS, CandidateRange.ALL_CANDIDATES, "ex-python"),
                ):
                    request = SearchRequest(kind, "native-scope", 0, 0, position, profile, 0, Cell.WHITE)
                    self.assertTrue(runtime.submit(request))
                    deadline = monotonic() + 5
                    reply = runtime.poll(request)
                    while reply is None and monotonic() < deadline:
                        sleep(.005)
                        reply = runtime.poll(request)
                    self.assertIsNotNone(reply)
                    self.assertEqual(reply.status, "complete")
                    result = reply.result
                    self.assertIsNotNone(result)
                    self.assertEqual((result.backend, result.candidate_range, result.score, result.passed),
                                     (backend, scope, expected.score, Cell.WHITE))
                    self.assertEqual((result.perspective, result.asset_id), (Cell.WHITE, ex_evaluation_asset(profile)))
            finally:
                runtime.close()
                self.assertTrue(runtime.wait_closed(5))
