from dataclasses import replace
from functools import partial
from hashlib import blake2b
from itertools import chain, count, repeat
from multiprocessing import get_context
from random import Random
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from reversi_ex.ai.bitboard import BitBoard
from reversi_ex.ai.profiles import DifficultyId, resolve_profile
from reversi_ex.ai.runtime import SearchKind, SearchRequest, SearchRuntime
from reversi_ex.ai.runtime import _ex_worker as run_ex_worker
from reversi_ex.ai.search import _Search, search_ex
from reversi_ex.ai.worker import search_ex_checkpoint
from reversi_ex.analysis.series import candidate_evaluation
from reversi_ex.application.configuration import AiSeatConfig, AnalysisConfig, MatchSettings
from reversi_ex.application.game import GameSession
from reversi_ex.application.match import MoveApplied
from reversi_ex.domain import (
    Cell, Mode, Victory, apply_move, count_discs, initial_position, legal_moves, resolve_turn,
)
from reversi_ex.domain.board import opponent
from reversi_ex.domain.modes import assemble_dungeon_position
from reversi_ex.storage.legacy_board import parse_legacy_board


def _ex_worker_at_stop_boundary(request, resolution, deadline, stopped, connection, *, at_boundary, sent_late):
    """Hold the last root move of depth two until the real supervisor forwards stop."""
    root_moves = len(legal_moves(resolution.position))
    play = _Search.play
    depth_two_moves = 0

    def delayed_play(search, move, side, other, depth, alpha, beta):
        nonlocal depth_two_moves
        line = play(search, move, side, other, depth, alpha, beta)
        if depth == 2:
            depth_two_moves += 1
            if depth_two_moves == root_moves:
                at_boundary.set()
                if not stopped.wait(3):
                    raise TimeoutError("Supervisor did not forward stop.")
        return line

    def publish_checkpoint(position, profile, *, cancelled, scoring_id, on_checkpoint, deadline):
        def publish(completed_at, result):
            on_checkpoint(completed_at, result)
            if result.depth == 2:
                sent_late.set()

        return search_ex_checkpoint(
            position, profile, cancelled=cancelled, scoring_id=scoring_id, on_checkpoint=publish, deadline=deadline,
        )

    with (
        patch.object(_Search, "play", delayed_play),
        patch("reversi_ex.ai.worker.search_ex_checkpoint", side_effect=publish_checkpoint),
    ):
        run_ex_worker(request, resolution, deadline, stopped, connection)


def _reference_features(position, perspective):
    """Count features from immutable cells, without using the search frontier."""
    other = opponent(perspective)
    width, height = position.topology.width, position.topology.height
    cells = {(x, y): position.cell_at((x, y)) for y in range(height) for x in range(width)}
    axes = ((1, 0), (0, 1), (1, 1), (1, -1))
    anchors = exposure = potential = anchor_risk = frontier_size = 0
    for (x, y), stone in cells.items():
        if stone is Cell.WALL:
            continue
        pairs = [
            (cells.get((x - dx, y - dy), Cell.WALL), cells.get((x + dx, y + dy), Cell.WALL))
            for dx, dy in axes
        ]
        anchor = all(Cell.WALL in pair for pair in pairs)
        if anchor:
            anchors += (stone is perspective) - (stone is other)
        if stone is Cell.EMPTY:
            adjacent = list(chain.from_iterable(pairs))
            own, theirs = adjacent.count(perspective), adjacent.count(other)
            frontier_size += own + theirs > 0
            exposure += own - theirs
            potential += (theirs > 0) - (own > 0)
            if anchor:
                anchor_risk += own - theirs
    return anchors, exposure, potential, anchor_risk, frontier_size


def _reference_value(position, depth, perspective):
    """Fixed-perspective minimax over immutable domain states."""
    resolution = resolve_turn(position)
    other = opponent(perspective)
    counts = count_discs(position)
    discs = counts.black - counts.white
    if perspective is Cell.WHITE:
        discs = -discs
    if resolution.result is not None:
        value = discs if position.victory is Victory.MOST else -discs
        return value + 8192 * ((value > 0) - (value < 0))

    current = resolution.position
    moves = legal_moves(current)
    if depth:
        values = (
            _reference_value(apply_move(current, move.coordinate)[0], depth - 1, perspective)
            for move in moves
        )
        return max(values) if current.side_to_move is perspective else min(values)

    anchors, exposure, potential, risk, frontier = _reference_features(position, perspective)
    mobility = len(legal_moves(position, perspective)) - len(legal_moves(position, other))
    occupied = counts.black + counts.white
    active = occupied + 2 * frontier
    if position.victory is Victory.LEAST:
        value = -(4 + 3 * occupied // active) * discs - 50 * anchors + exposure + 8 * mobility
    else:
        value = (1 + 3 * occupied // active) * discs + 24 * anchors - exposure + potential + 8 * mobility - 2 * risk
    return max(-8191, min(8191, value))


class ExSearchTest(unittest.TestCase):
    def assert_legal_variations(self, position, result):
        for candidate in result.candidates:
            with self.subTest(move=candidate.move):
                self.assertEqual(candidate.pv[0], candidate.move)
                self.assertLessEqual(len(candidate.pv), result.depth)
                current = position
                for move in candidate.pv:
                    resolution = resolve_turn(current)
                    self.assertIsNone(resolution.result)
                    current, _ = apply_move(resolution.position, move)
                if len(candidate.pv) < result.depth or result.completeness == "exact":
                    self.assertIsNotNone(resolve_turn(current).result)
                if result.value_kind == "ex_points":
                    self.assertEqual(candidate.score, _reference_value(current, 0, result.perspective))
                else:
                    counts = count_discs(current)
                    difference = counts.black - counts.white
                    if result.perspective is Cell.WHITE:
                        difference = -difference
                    self.assertEqual(candidate.score, difference)

    def test_finite_depth_candidates_match_reference_including_internal_pass(self):
        opening = initial_position(width=4, height=4)
        white = parse_legacy_board(".BW.\n.BB.\n.BBB\n....", side_to_move=Cell.WHITE)
        walled_least = parse_legacy_board(
            ".BW.\n.BB.\n.BBB\n..##", side_to_move=Cell.WHITE, victory=Victory.LEAST
        )
        passed_child, _ = apply_move(white, (0, 0))
        self.assertIs(resolve_turn(passed_child).passed, Cell.BLACK)
        odd_walled = parse_legacy_board("##.#.\n#..B.\n.WBB.\n..WB#\n..#..\n.....\n...##")
        for position in (opening, replace(opening, victory=Victory.LEAST), white, walled_least, odd_walled):
            for depth in (1, 2, 3, 4):
                with self.subTest(side=position.side_to_move, victory=position.victory, depth=depth):
                    profile = replace(resolve_profile("ex", "normal"), level=depth, budget_ms=1500)
                    result = search_ex(position, profile)
                    expected = {
                        move.coordinate: _reference_value(
                            apply_move(position, move.coordinate)[0], depth - 1, position.side_to_move
                        )
                        for move in legal_moves(position)
                    }
                    self.assertEqual((result.status, result.depth), ("complete", depth))
                    self.assertEqual(result.value_kind, "ex_points")
                    self.assertIs(result.perspective, position.side_to_move)
                    self.assertEqual({c.move: c.score for c in result.candidates}, expected)
                    self.assertEqual(result.score, max(expected.values()))
                    self.assert_legal_variations(position, result)

    def test_exact_search_maximizes_the_objective_but_returns_raw_disc_difference(self):
        position = initial_position(width=4, height=4)
        for _ in range(8):
            current = resolve_turn(position).position
            position, _ = apply_move(current, legal_moves(current)[0].coordinate)
        for victory in Victory:
            for side in (Cell.BLACK, Cell.WHITE):
                current = replace(position, victory=victory, side_to_move=side)
                normalized = resolve_turn(current).position
                depth = current.stones.count(Cell.EMPTY)
                result = search_ex(current, resolve_profile("ex", "master"))
                utility = {
                    move.coordinate: _reference_value(
                        apply_move(normalized, move.coordinate)[0], depth - 1, side
                    )
                    for move in legal_moves(normalized)
                }
                expected = {}
                for coordinate, value in utility.items():
                    difference = value - 8192 * ((value > 0) - (value < 0))
                    expected[coordinate] = difference if victory is Victory.MOST else -difference
                best = max(utility.values()) if normalized.side_to_move is side else min(utility.values())
                self.assertEqual(utility[result.candidates[0].move], best)
                self.assertEqual({c.move: c.score for c in result.candidates}, expected)
                self.assertEqual(result.value_kind, "exact_disc_difference")
                self.assertEqual((result.scoring_id, result.completeness), ("actual_discs", "exact"))
                self.assert_legal_variations(current, result)

    def test_proven_early_finish_with_empty_squares_returns_exact_score(self):
        position = parse_legacy_board(".WB#\n####\n###.\n###.", victory=Victory.LEAST)
        result = search_ex(position, resolve_profile("ex", "very_easy"))
        self.assertEqual((result.value_kind, result.depth, result.score), ("exact_disc_difference", 1, 3))
        self.assert_legal_variations(position, result)

    def test_mixed_candidates_keep_raw_exact_margin_and_their_search_rank(self):
        profile = resolve_profile("ex", "very_easy")
        fixtures = (
            (".B..\nBWW.\n....\n....", (3, 1), (1, 2), 5, 3),
            ("#.###\nBW.WB\n#B###\n#####", (2, 1), (1, 0), 6, 114),
        )
        for board, exact_move, shallow_move, margin, points in fixtures:
            position = parse_legacy_board(board)
            with self.subTest(board=board):
                result = search_ex(position, profile)
                exact = candidate_evaluation(result, result.candidates[0])
                self.assertEqual(result.candidates[0].move, exact_move)
                self.assertEqual((exact.score, exact.value_kind, exact.unit), (margin, "exact_disc_difference", "discs"))
                self.assertEqual((exact.bound, exact.completeness, exact.depth), ("exact", "exact", 1))
                self.assertEqual((exact.status, exact.source, exact.asset_id, exact.pv_sources),
                                 ("complete", "search", "builtin", ("search",)))
                self.assertEqual((result.value_kind, result.score, result.bound, result.completeness),
                                 ("terminal_line_disc_difference", margin, None, "estimated"))
                shallow = next(candidate for candidate in result.candidates if candidate.move == shallow_move)
                estimate = candidate_evaluation(result, shallow)
                self.assertEqual((estimate.score, estimate.value_kind, estimate.unit), (points, "ex_points", "pt"))

                least = search_ex(replace(position, victory=Victory.LEAST), profile)
                self.assertEqual(least.candidates[-1].move, exact_move)
                self.assertEqual(least.candidates[-1].score, margin)
                self.assertEqual(least.candidates[-1].value_kind, "exact_disc_difference")
                self.assertEqual(least.value_kind, "ex_points")

                passed = search_ex(position.with_turn(Cell.WHITE), profile)
                self.assertIs(passed.passed, Cell.WHITE)
                self.assertEqual(passed.candidates[0].move, exact_move)
                self.assertEqual(passed.candidates[0].score, -margin)
                self.assertIs(candidate_evaluation(passed, passed.candidates[0]).perspective, Cell.WHITE)

    def test_explicit_actual_discs_requires_proof_at_the_root(self):
        position = parse_legacy_board(".B..\nBWW.\n....\n....")
        profile = resolve_profile("ex", "very_easy")
        reached = search_ex(position, profile, scoring_id="actual_discs")
        self.assertEqual(
            (reached.status, reached.value_kind, reached.score, reached.bound, reached.completeness),
            ("incomplete", "terminal_line_disc_difference", 5, None, "estimated"),
        )
        self.assertEqual(reached.candidates[0].value_kind, "exact_disc_difference")

        passed = search_ex(position.with_turn(Cell.WHITE), profile, scoring_id="actual_discs")
        self.assertEqual((passed.status, passed.passed, passed.score), ("incomplete", Cell.WHITE, -5))

        least = replace(position, victory=Victory.LEAST)
        unresolved = search_ex(least, profile, scoring_id="actual_discs")
        self.assertEqual(
            (unresolved.status, unresolved.value_kind, unresolved.scoring_id, unresolved.score),
            ("incomplete", "uncomputed", "actual_discs", None),
        )
        self.assertEqual(unresolved.candidates[0].value_kind, "ex_points")
        losing = unresolved.candidates[-1]
        self.assertEqual((losing.move, losing.score, losing.value_kind), ((3, 1), 5, "exact_disc_difference"))

        solved_board = parse_legacy_board(".WB#\n####\n###.\n###.", victory=Victory.LEAST)
        proved = search_ex(solved_board, profile, scoring_id="actual_discs")
        self.assertEqual(
            (proved.status, proved.value_kind, proved.score, proved.bound, proved.completeness),
            ("complete", "exact_disc_difference", 3, "exact", "exact"),
        )
        terminal = resolve_turn(apply_move(solved_board, (0, 0))[0]).position
        self.assertEqual(
            search_ex(terminal, profile, scoring_id="actual_discs").value_kind, "terminal_disc_difference",
        )

    def test_terminal_pv_with_unresolved_replies_is_only_a_terminal_line(self):
        position = parse_legacy_board("...B\n.WBB\n.BWB\n...W")
        result = search_ex(position, replace(resolve_profile("ex", "very_easy"), level=2))
        candidate = result.candidates[0]
        self.assertEqual((candidate.move, candidate.score, candidate.pv), ((1, 3), 8, ((1, 3), (0, 0))))
        self.assertEqual((candidate.value_kind, candidate.completeness, candidate.bound),
                         ("terminal_line_disc_difference", "estimated", None))
        child, _ = apply_move(position, candidate.move)
        self.assertTrue(any(
            resolve_turn(apply_move(resolve_turn(child).position, reply.coordinate)[0]).result is None
            for reply in legal_moves(resolve_turn(child).position)
        ))

    def test_least_evaluation_changes_the_choice_and_preserves_legacy_scale(self):
        position = initial_position()
        for _ in range(6):
            position = resolve_turn(position).position
            position, _ = apply_move(position, legal_moves(position)[0].coordinate)
        profile = resolve_profile("ex", "very_easy")
        least = replace(position, victory=Victory.LEAST)
        most_result = search_ex(position, profile)
        least_result = search_ex(least, profile)
        self.assertEqual((most_result.scoring_id, least_result.scoring_id), ("ex_pt_v2_most", "ex_pt_v2_least"))
        self.assertNotEqual(least_result.candidates[0].move, most_result.candidates[-1].move)

        legacy_result = search_ex(least, replace(profile, engine_version="ex-v1"))
        self.assertEqual(legacy_result.scoring_id, "ex_pt_v1_least")
        for candidate in legacy_result.candidates:
            child, _ = apply_move(least, candidate.move)
            counts = count_discs(child)
            mobility = len(legal_moves(child, Cell.BLACK)) - len(legal_moves(child, Cell.WHITE))
            corners = [child.cell_at(square) for square in ((0, 0), (7, 0), (0, 7), (7, 7))]
            corner_difference = corners.count(Cell.BLACK) - corners.count(Cell.WHITE)
            expected = -2 * (counts.black - counts.white) - 18 * corner_difference + 3 * mobility
            self.assertEqual(candidate.score, expected)

    def test_all_modes_return_all_opening_candidates_for_both_colors(self):
        dungeon = assemble_dungeon_position(
            9, 11, [[(x + 2 * y) % 7 != 0 for x in range(9)] for y in range(11)],
            (3, 4), wall_overrides=((4, 5),), victory=Victory.LEAST,
        )
        sandbox = initial_position(Mode.SANDBOX, width=64, height=64)
        stones = bytearray(sandbox.stones)
        opening = ((60, 30), (61, 30), (60, 31), (61, 31))
        colors = (Cell.BLACK, Cell.WHITE, Cell.WHITE, Cell.BLACK)
        for coordinate, color in zip(opening, colors, strict=True):
            stones[sandbox.topology.index_at(coordinate)] = color
        boards = (
            initial_position(), initial_position(Mode.CORNER_WALLS, 7, 9),
            initial_position(Mode.LEAST), initial_position(Mode.RIVER64),
            replace(sandbox, stones=bytes(stones), victory=Victory.LEAST), dungeon,
        )
        for mode, board in zip(Mode, boards, strict=True):
            for side in (Cell.BLACK, Cell.WHITE):
                with self.subTest(mode=mode, side=side):
                    position = board.with_turn(side)
                    expected = {move.coordinate for move in legal_moves(position)}
                    self.assertGreater(len(expected), 1)
                    result = search_ex(position, resolve_profile("ex", "very_easy"))
                    self.assertEqual((result.status, result.depth), ("complete", 1))
                    self.assertEqual({candidate.move for candidate in result.candidates}, expected)
                    self.assert_legal_variations(position, result)

    def test_all_six_real_game_profiles_and_repeatable_lower_difficulty_draws(self):
        position = parse_legacy_board(
            "BBBBBBBB\nBBBBBBBB\nBBBBBBBB\nBBBWWBBB\nBB.WB.WB\nBBWB.WBB\nBB.B.WBB\nBBBBBBBB"
        )
        runtime = SearchRuntime()

        def close_runtime():
            runtime.close()
            self.assertTrue(runtime.wait_closed(5))

        self.addCleanup(close_runtime)

        def first_turn(difficulty, color, match_id):
            current = position.with_turn(color)
            seat = AiSeatConfig.choose("ex", difficulty)
            settings = MatchSettings(seat if color is Cell.BLACK else None, seat if color is Cell.WHITE else None)
            game = GameSession.start(current, settings=settings, match_id=match_id)
            # Compare the normal spawned game choice against the ranked search result.
            game.update(runtime)
            deadline = monotonic() + 5
            events = ()
            while not events and monotonic() < deadline:
                events = game.update(runtime)
                if not events:
                    sleep(0.005)
            self.assertTrue(events, game.ai_reply)
            played = events[0]
            self.assertIsInstance(played, MoveApplied)
            self.assertIs(played.color, color)
            self.assertEqual(game.settings.seat(color).profile, seat.profile)
            result = search_ex(current, seat.profile)
            self.assertGreater(len(result.candidates), 1)
            self.assertEqual(result.depth, min(seat.profile.level or 5, 5))
            if difficulty in (DifficultyId.VERY_EASY, DifficultyId.EASY):
                seed = int.from_bytes(blake2b(f"{match_id}:{int(color)}:0".encode(), digest_size=8).digest())
                pool = result.candidates[:3 if difficulty is DifficultyId.VERY_EASY else 2]
                self.assertEqual(played.move.coordinate, Random(seed).choice(pool).move)
            else:
                self.assertEqual(played.move.coordinate, result.candidates[0].move)
            return played.move.coordinate

        for difficulty in DifficultyId:
            for color in (Cell.BLACK, Cell.WHITE):
                with self.subTest(difficulty=difficulty, side=color):
                    first_turn(difficulty, color, "rx05-a")
        for difficulty, other_seed in ((DifficultyId.VERY_EASY, "rx05-c"), (DifficultyId.EASY, "rx05-b")):
            first = first_turn(difficulty, Cell.BLACK, "rx05-a")
            self.assertEqual(first_turn(difficulty, Cell.BLACK, "rx05-a"), first)
            self.assertNotEqual(first_turn(difficulty, Cell.BLACK, other_seed), first)

    def test_real_analysis_keeps_ranked_candidates_without_applying_a_move(self):
        profile = AnalysisConfig.choose("ex", "very_easy")
        game = GameSession.start(settings=MatchSettings(black=None, white=None, analysis=profile))
        runtime = SearchRuntime()
        try:
            request = game.request_analysis(runtime)
            deadline = monotonic() + 5
            while game.analysis_reply is None and monotonic() < deadline:
                game.update(runtime)
                sleep(0.005)
            self.assertIsNotNone(game.analysis_reply)
            self.assertEqual(game.analysis_reply.request, request)
            self.assertEqual(game.analysis_reply.result, search_ex(game.latest.position, profile.profile))
            self.assertEqual(len(game.events), 0)
        finally:
            runtime.close()
            self.assertTrue(runtime.wait_closed(5))

    def test_spawned_actual_disc_requests_deliver_typed_incomplete_results(self):
        position = parse_legacy_board(".B..\nBWW.\n....\n....").with_turn(Cell.WHITE)
        profile = resolve_profile("ex", "very_easy")
        runtime = SearchRuntime()
        try:
            for victory, value_kind, score in (
                (Victory.MOST, "terminal_line_disc_difference", -5),
                (Victory.LEAST, "uncomputed", None),
            ):
                with self.subTest(victory=victory):
                    board = replace(position, victory=victory)
                    request = SearchRequest(
                        SearchKind.ANALYSIS, "actual-disc-test", 0, 0, board, profile, 0,
                        board.side_to_move, scoring_id="actual_discs",
                    )
                    self.assertTrue(runtime.submit(request))
                    deadline = monotonic() + 5
                    reply = runtime.poll(request)
                    while reply is None and monotonic() < deadline:
                        sleep(0.005)
                        reply = runtime.poll(request)
                    self.assertIsNotNone(reply)
                    self.assertEqual((reply.request, reply.status), (request, "incomplete"))
                    result = reply.result
                    self.assertEqual((result.value_kind, result.score, result.passed), (value_kind, score, Cell.WHITE))
                    self.assertTrue(result.candidates)
                    self.assertEqual(result, search_ex(board, profile, scoring_id="actual_discs"))
        finally:
            runtime.close()
            self.assertTrue(runtime.wait_closed(5))

    def test_pass_keeps_original_perspective_and_terminal_with_empties_has_exact_score(self):
        profile = resolve_profile("ex", "very_easy")
        forced_pass = parse_legacy_board(".WB#\n####\n####\n####", side_to_move=Cell.WHITE)
        result = search_ex(forced_pass, profile)
        self.assertIs(result.passed, Cell.WHITE)
        self.assertIs(result.perspective, Cell.WHITE)
        self.assertEqual((result.candidates[0].move, result.score, result.depth), ((0, 0), -3, 1))
        self.assert_legal_variations(forced_pass, result)

        terminal = parse_legacy_board("B...\n.#..\n....\n....", side_to_move=Cell.WHITE, victory=Victory.LEAST)
        result = search_ex(terminal, profile)
        self.assertEqual((result.candidates, result.score, result.depth), ((), -1, 0))
        self.assertEqual((result.value_kind, result.completeness), ("terminal_disc_difference", "exact"))
        self.assertIs(resolve_turn(terminal).result.winner, Cell.WHITE)

    def test_timeout_keeps_complete_iteration_or_marks_unscored_fallback(self):
        position = initial_position()
        with patch("reversi_ex.ai.search.monotonic", return_value=0.0) as clock:
            shallow = search_ex(position, resolve_profile("ex", "very_easy"))
        self.assertEqual(shallow.depth, 1)

        clock_ticks = chain(repeat(0.0, clock.call_count + 3), repeat(1.0))
        with patch("reversi_ex.ai.search.monotonic", side_effect=clock_ticks):
            timed = search_ex(position, resolve_profile("ex", "normal"))
        self.assertEqual(timed, replace(shallow, status="timeout"))

        expired = replace(resolve_profile("ex", "normal"), budget_ms=0)
        result = search_ex(position, expired)
        self.assertEqual((result.status, result.source, result.value_kind), ("timeout", "fallback", "uncomputed"))
        self.assertIsNone(result.depth)
        self.assertIsNone(result.score)
        self.assertIn(result.candidates[0].move, [move.coordinate for move in legal_moves(position)])

    def test_dense_wide_root_checks_the_deadline_during_candidate_discovery(self):
        position = parse_legacy_board("\n".join([".BW..WB." * 8] * 64), side_to_move=Cell.WHITE)
        legal = {move.coordinate for move in legal_moves(position)}
        with (
            patch("reversi_ex.ai.search.monotonic", side_effect=chain(repeat(0.0, 5), repeat(1.0))),
            patch.object(BitBoard, "flips", autospec=True, side_effect=BitBoard.flips) as scan,
        ):
            result = search_ex(position, resolve_profile("ex", "very_easy"))
        self.assertEqual((result.status, result.source, result.depth), ("timeout", "fallback", None))
        self.assertIn(result.candidates[0].move, legal)
        self.assertLess(scan.call_count, len(legal))

    def test_a_full_transposition_table_keeps_candidate_scores_and_legal_variations(self):
        position = initial_position(Mode.CORNER_WALLS, 7, 9, victory=Victory.LEAST)
        profile = resolve_profile("ex", "normal")
        full = search_ex(position, profile)
        with patch("reversi_ex.ai.search._TABLE_LIMIT", 1):
            limited = search_ex(position, profile)
        self.assertEqual((full.depth, limited.depth), (4, 4))
        self.assertEqual([(c.move, c.score) for c in full.candidates], [(c.move, c.score) for c in limited.candidates])
        self.assert_legal_variations(position, limited)

    def test_cancellation_does_not_publish_an_interrupted_result(self):
        position = initial_position()
        profile = resolve_profile("ex", "normal")
        callbacks = count()
        for cancelled in (lambda: True, lambda: next(callbacks) >= 10):
            result = search_ex(position, profile, cancelled=cancelled)
            self.assertEqual((result.status, result.candidates, result.depth), ("cancelled", (), None))
            self.assertEqual(result.value_kind, "uncomputed")

    def test_worker_stop_returns_only_the_last_complete_root_iteration(self):
        position = parse_legacy_board(".B..\nBWW.\n....\n....")
        profile = resolve_profile("ex", "normal")
        expected = search_ex(position, replace(profile, level=1))
        original_play = _Search.play
        stopped = False

        def play(search, move, side, other, depth, alpha, beta):
            nonlocal stopped
            line = original_play(search, move, side, other, depth, alpha, beta)
            if depth == 2:
                stopped = True
            return line

        with (
            patch.object(_Search, "play", play),
            patch("reversi_ex.ai.search.monotonic", return_value=0.0),
        ):
            result = search_ex_checkpoint(position, profile, cancelled=lambda: stopped)
        self.assertTrue(stopped)
        self.assertEqual(result, replace(expected, status="partial"))
        self.assertEqual(candidate_evaluation(result, result.candidates[0]).status, "complete")

        inactive = search_ex_checkpoint(position, profile, cancelled=lambda: True)
        self.assertEqual((inactive.status, inactive.score, inactive.candidates), ("cancelled", None, ()))

    def test_worker_timestamps_depth_completed_after_parent_stop_before_child_signal(self):
        position = initial_position(width=4, height=4)
        root_moves = len(legal_moves(position))
        profile = replace(resolve_profile("ex", "very_easy"), level=3)
        checkpoints = []
        original_play = _Search.play
        depth_two_moves = 0
        completed_at = 0.01
        stop_at = 0.02
        forwarded_stop = False

        def play(search, move, side, other, depth, alpha, beta):
            nonlocal depth_two_moves, completed_at, forwarded_stop
            line = original_play(search, move, side, other, depth, alpha, beta)
            if depth == 2:
                depth_two_moves += 1
                if depth_two_moves == root_moves:
                    completed_at = 0.03
                    forwarded_stop = True
            return line

        with (
            patch.object(_Search, "play", play),
            patch("reversi_ex.ai.search.monotonic", side_effect=lambda: completed_at),
        ):
            final = search_ex_checkpoint(
                position, profile, cancelled=lambda: forwarded_stop,
                on_checkpoint=lambda stamp, result: checkpoints.append((stamp, result)),
            )
        self.assertEqual([(stamp, result.depth) for stamp, result in checkpoints], [(0.01, 1), (0.03, 2)])
        self.assertEqual(final, replace(checkpoints[-1][1], status="partial"))
        eligible = [result for stamp, result in checkpoints if stamp <= stop_at]
        self.assertEqual(eligible, [search_ex(position, replace(profile, level=1))])

    def test_spawned_analysis_stop_keeps_earlier_depth_when_worker_sends_late_depth(self):
        context = get_context("spawn")
        at_boundary, sent_late = context.Event(), context.Event()
        position = initial_position(width=4, height=4)
        profile = replace(resolve_profile("ex", "normal"), level=3, budget_ms=1500)
        request = SearchRequest(
            SearchKind.ANALYSIS, "stop-boundary-test", 0, 0, position, profile, 0, position.side_to_move,
        )
        runtime = SearchRuntime()
        try:
            target = partial(_ex_worker_at_stop_boundary, at_boundary=at_boundary, sent_late=sent_late)
            with patch("reversi_ex.ai.runtime._ex_worker", target):
                self.assertTrue(runtime.submit(request))
                self.assertTrue(at_boundary.wait(5), "The child did not reach the final root move of depth two.")
                runtime.stop_analysis(request)
                self.assertTrue(sent_late.wait(5), "The child did not send depth two after stop.")
                deadline = monotonic() + 5
                reply = runtime.poll(request)
                while reply is None and monotonic() < deadline:
                    sleep(0.005)
                    reply = runtime.poll(request)
            self.assertIsNotNone(reply)
            self.assertEqual((reply.request, reply.status), (request, "partial"))
            expected = search_ex(position, replace(profile, level=1))
            self.assertEqual(reply.result, replace(expected, status="partial"))
        finally:
            runtime.close()
            self.assertTrue(runtime.wait_closed(5))

    def test_8_by_8_master_returns_a_legal_ex_result(self):
        # A standard-sized late game position keeps this MASTER check bounded.
        position = parse_legacy_board(
            "WWWWWWWB\nWWWWWWWB\nWWWWWWWB\nWWWWWWWB\n"
            "WWWWWWWB\nWWWWWWWB\nWWWWWWBB\n.WBBBBBB"
        )
        result = search_ex(position, resolve_profile("ex", "master"))
        self.assertEqual((result.status, result.source, result.depth), ("complete", "search", 1))
        self.assertEqual(result.candidates[0].move, (0, 7))
        self.assert_legal_variations(position, result)
        with self.assertRaises(ValueError):
            search_ex(position, resolve_profile("egaroucid", "master"))
