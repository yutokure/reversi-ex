from dataclasses import replace
import os
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from reversi_ex.ai.native import NativeResult
from reversi_ex.ai.profiles import DifficultyId, EngineId, resolve_profile
from reversi_ex.ai.result import Candidate, EngineResult
from reversi_ex.ai.runtime import SearchKind, SearchReply, SearchRequest, SearchRuntime
from reversi_ex.analysis import StudyAnalysis
from reversi_ex.application.configuration import AiSeatConfig, AnalysisConfig, MatchSettings
from reversi_ex.application.game import GameSession, MatchPhase
from reversi_ex.application.match import AiConfigurationChanged, MatchStateError, MoveApplied, TurnPassed
from reversi_ex.domain import Cell, Mode, Victory, initial_position, legal_moves
from reversi_ex.storage.legacy_board import parse_legacy_board
from reversi_ex.storage.match_records import match_from_dict, match_to_dict
from reversi_ex.study.standard import parse_standard_transcript


def _first_move(position):
    return legal_moves(position)[0].coordinate


def _reply(request, coordinate=None):
    result = EngineResult(
        (Candidate(_first_move(request.position) if coordinate is None else coordinate, 1),),
        "ex_points", request.side_to_move, "ex_pt_v1_most", "search", "complete", 1,
    )
    return SearchReply(request, "complete", result)


class _FakeRuntime:
    def __init__(self):
        self.requests = []
        self.cancelled = []
        self.inbox = {}

    def prepare_native(self, request):
        return None

    def submit(self, request):
        self.requests.append(request)
        return True

    def cancel(self, request):
        self.cancelled.append(request)

    def poll(self, request):
        return self.inbox.pop(request.job_id, None)


class GameSessionTests(unittest.TestCase):
    def test_normal_egaroucid_preliminary_move_keeps_its_actual_depth_in_replay(self):
        settings = MatchSettings(black=AiSeatConfig.choose("egaroucid", "normal"), white=None)
        game = GameSession.start(settings=settings, animate=False)
        runtime = _FakeRuntime()
        game.update(runtime)
        request, = runtime.requests
        candidate = Candidate(_first_move(game.latest.position), 3)
        partial = NativeResult(
            (candidate,), "egaroucid_disc_difference", request.side_to_move, "egaroucid_discs", "search", "timeout",
            1, score=3, backend="egaroucid-generic", search_policy="level_capped",
            search_revision="egaroucid-bridge-r2", preliminary=True, completeness="level_6_presearch",
        )
        event, = game.accept_ai_reply(SearchReply(request, "timeout", partial))
        self.assertEqual((event.search.depth, event.search.preliminary), (1, True))
        saved = match_to_dict(game)
        self.assertEqual(match_from_dict(saved).latest.last_move.search, event.search)
        trace = saved["events"][0]["search"]
        del trace["depth"], trace["preliminary"]
        self.assertEqual(match_from_dict(saved).latest.last_move.search, replace(event.search, depth=None, preliminary=None))

    def test_trial_player_color_and_starting_color_are_independent(self):
        settings = MatchSettings(black=AiSeatConfig.choose("ex", "normal"), white=None)
        opening = initial_position()
        game = GameSession.start_trial(opening, settings=settings, animate=False)
        self.assertIs(game.initial_position.side_to_move, Cell.WHITE)
        self.assertTrue(game.can_move)
        game.submit_move(_first_move(game.latest.position))
        self.assertFalse(game.can_move)

        forced_pass = parse_legacy_board(".BW#\n####\n####\n####")
        game = GameSession.start_trial(forced_pass, settings=settings, starting_color=Cell.BLACK)
        self.assertIs(game.initial_position.side_to_move, Cell.BLACK)
        self.assertIs(game.latest.position.side_to_move, Cell.WHITE)
        self.assertEqual(game.events, (TurnPassed(game.match_id, 1, Cell.BLACK),))
        game.submit_move((0, 0))
        game.show_first()
        self.assertFalse(game.can_retry_from_displayed)
        game.show_sequence(1)
        self.assertTrue(game.can_retry_from_displayed)
        replay = game.retry_from_displayed()
        self.assertEqual(replay.events, (TurnPassed(replay.match_id, 1, Cell.BLACK),))
        self.assertEqual(replay.trial_parent.sequence, 1)
        self.assertTrue(replay.can_move)

    def test_only_sandbox_history_at_a_human_turn_can_retry(self):
        for mode in (Mode.NORMAL, Mode.SANDBOX):
            game = GameSession.start(initial_position(), mode=mode, animate=False)
            game.submit_move(_first_move(game.latest.position))
            runtime = _FakeRuntime()
            game.update(runtime)
            request = runtime.requests[0]
            game.accept_ai_reply(_reply(request))
            game.show_sequence(1)
            self.assertFalse(game.can_retry_from_displayed)
            with self.assertRaises(MatchStateError):
                game.retry_from_displayed()
            game.show_first()
            self.assertEqual(game.can_retry_from_displayed, mode is Mode.SANDBOX)

    def test_local_moves_only_during_live_turn_and_after_animation(self):
        game = GameSession.start(settings=MatchSettings(white=None))
        runtime = _FakeRuntime()
        move, = game.submit_move((3, 2))
        self.assertEqual(move.move.coordinate, (3, 2))
        self.assertEqual(game.latest.position.cell_at((3, 3)), Cell.BLACK)
        with self.assertRaises(MatchStateError):
            game.submit_move(_first_move(game.latest.position))
        token = game.animation_token
        game.finish_animation(token)
        game.update(runtime)
        self.assertTrue(game.can_move)
        self.assertEqual(runtime.requests, [])
        self.assertEqual(game.submit_move(_first_move(game.latest.position))[0].color, Cell.WHITE)

    def test_reply_and_animation_from_old_profile_are_invalid_after_change(self):
        game = GameSession.start()
        runtime = _FakeRuntime()
        game.submit_move((3, 2))
        old_token = game.animation_token
        game.update(runtime)
        old = runtime.requests[-1]
        self.assertEqual(game.accept_ai_reply(_reply(old)), ())
        new_ai = AiSeatConfig.choose("egaroucid", "easy")
        event = game.change_ai(Cell.WHITE, new_ai)
        self.assertIsInstance(event, AiConfigurationChanged)
        self.assertEqual((event.before.profile.difficulty_id, event.after), (DifficultyId.NORMAL, new_ai))
        self.assertEqual(game.latest.position_revision, old.position_revision)
        self.assertEqual(game.settings.analysis.profile.engine_id, EngineId.EX)
        game.update(runtime)
        new = runtime.requests[-1]
        self.assertEqual(new.position_hash, old.position_hash)
        self.assertEqual(new.seed, old.seed)
        self.assertEqual(new.settings_revision, 1)
        self.assertEqual(new.profile, new_ai.profile)
        self.assertEqual(game.finish_animation(old_token), ())
        self.assertEqual(game.accept_ai_reply(_reply(old)), ())
        made, = game.accept_ai_reply(_reply(new))
        self.assertEqual(made.color, Cell.WHITE)
        self.assertEqual(runtime.cancelled[0], old)

    def test_requests_match_every_field_and_analysis_never_moves(self):
        game = GameSession.start()
        runtime = _FakeRuntime()
        game.submit_move((3, 2))
        game.update(runtime)
        request = runtime.requests[-1]
        analysis = game.request_analysis(runtime)
        self.assertEqual(analysis.kind, SearchKind.ANALYSIS)
        for foreign in (
            analysis,
            replace(request, job_id="other"),
            replace(request, document_id="other"),
            replace(request, node_id=-1),
            replace(request, position_revision=80),
            replace(request, position=initial_position()),
            replace(request, color=Cell.BLACK),
            replace(request, rules_id="other"),
            replace(request, seed=request.seed + 1),
            replace(request, settings_revision=3),
            replace(request, profile=replace(request.profile, engine_version="other")),
            replace(request, profile=replace(request.profile, budget_ms=70)),
        ):
            with self.subTest(foreign=foreign.job_id, kind=foreign.kind):
                game.accept_ai_reply(replace(_reply(request), request=foreign))
                self.assertIsNone(game.ai_reply)
        runtime.inbox[analysis.job_id] = _reply(analysis)
        self.assertEqual(game.update(runtime), ())
        self.assertEqual(game.analysis_reply.request, analysis)
        # Wrong-square replies fail at reception and cannot become an animated move.
        game.accept_ai_reply(_reply(request, (-1, 0)))
        self.assertEqual(game.ai_reply.status, "failed")
        token = game.animation_token
        self.assertEqual(game.finish_animation(token), ())
        self.assertEqual(game.latest.sequence, 1)

    def test_pause_and_history_discard_received_moves_even_at_same_latest_board(self):
        for action in ("pause", "review"):
            with self.subTest(action=action):
                game = GameSession.start()
                runtime = _FakeRuntime()
                game.submit_move((3, 2))
                game.update(runtime)
                request = runtime.requests[-1]
                game.accept_ai_reply(_reply(request))
                token = game.animation_token
                if action == "pause":
                    game.pause()
                    game.update(runtime)
                    game.resume()
                else:
                    game.show_first()
                    game.update(runtime)
                    game.show_latest()
                self.assertEqual(runtime.requests, [request])
                self.assertEqual(game.finish_animation(token), ())
                self.assertEqual(game.accept_ai_reply(_reply(request)), ())
                game.update(runtime)
                new = runtime.requests[-1]
                self.assertEqual(new.position_hash, request.position_hash)
                self.assertNotEqual(new.job_id, request.job_id)
                self.assertIsInstance(game.accept_ai_reply(_reply(new))[0], MoveApplied)

    def test_analysis_change_leaves_game_request_and_seats_untouched(self):
        game = GameSession.start()
        runtime = _FakeRuntime()
        game.submit_move((3, 2))
        game.update(runtime)
        game_request = runtime.requests[-1]
        analysis_request = game.request_analysis(runtime)
        game.change_analysis(AnalysisConfig.choose("egaroucid", "easy", visible=True))
        self.assertEqual(runtime.cancelled, [analysis_request])
        self.assertEqual(game.controller_revision(Cell.WHITE), 0)
        self.assertEqual(game.analysis_revision, 1)
        self.assertEqual(game.settings.white.profile, game_request.profile)
        game.update(runtime)
        self.assertEqual(runtime.requests[-1].profile.engine_id, EngineId.EGAROUCID)
        self.assertEqual(game.accept_ai_reply(_reply(game_request)), ())
        self.assertEqual(game.finish_animation(game.animation_token)[0].color, Cell.WHITE)

    def test_incompatible_opening_preserves_selection_and_rejects_move_until_changed(self):
        game = GameSession.start(
            initial_position(Mode.NORMAL, 4, 4),
            settings=MatchSettings(white=AiSeatConfig.choose("egaroucid", "easy")),
        )
        self.assertIn("8×8", game.start_issue())
        self.assertEqual(game.settings.white.profile.engine_id, EngineId.EGAROUCID)
        with self.assertRaises(MatchStateError):
            game.submit_move(_first_move(game.latest.position))
        game.change_ai(Cell.WHITE, AiSeatConfig.choose("ex", "easy"))
        self.assertTrue(game.can_move)

    def test_ai_spectating_uses_independent_seats_and_cannot_reward(self):
        game = GameSession.start(
            settings=MatchSettings(
                black=AiSeatConfig.choose("ex", "master"), white=AiSeatConfig.choose("egaroucid", "easy"),
                analysis=AnalysisConfig.choose("ex", "normal"),
            ),
            animate=False,
        )
        runtime = _FakeRuntime()
        for wanted in (EngineId.EX, EngineId.EGAROUCID):
            with self.assertRaises(MatchStateError):
                game.submit_move(_first_move(game.latest.position))
            game.update(runtime)
            request = runtime.requests[-1]
            self.assertEqual(request.profile.engine_id, wanted)
            self.assertTrue(game.accept_ai_reply(_reply(request)))
        game.end()
        self.assertEqual(game.phase, MatchPhase.STOPPED)
        self.assertIsNone(game.reward)
        rematch = game.rematch()
        self.assertEqual(rematch.settings, game.settings)
        self.assertIs(rematch.initial_position, game.initial_position)
        self.assertNotEqual(rematch.match_id, game.match_id)


class SearchRuntimeTests(unittest.TestCase):
    def test_saved_ex_v1_and_new_ex_v2_both_run_in_the_search_worker(self):
        modern = resolve_profile("ex", "easy")
        for version in ("ex-v1", "ex-v2", "ex-unknown"):
            with self.subTest(version=version):
                profile = replace(modern, engine_version=version)
                game = GameSession.start(settings=MatchSettings(black=AiSeatConfig(profile), white=None))
                saved = match_from_dict(match_to_dict(game))
                request = SearchRequest(
                    SearchKind.GAME, saved.match_id, 0, 0, saved.latest.position,
                    saved.settings.black.profile, 0, Cell.BLACK,
                )
                self.assertTrue(self.runtime.submit(request))
                reply = self._wait(request)
                self.assertEqual(reply.request.profile, profile)
                if version == "ex-unknown":
                    self.assertEqual(reply.status, "engine_version_mismatch")
                else:
                    self.assertEqual(reply.status, "complete")
                    self.assertTrue(reply.result.candidates)
    def setUp(self):
        self.runtime = SearchRuntime()
        self.addCleanup(self._close_runtime)

    def _close_runtime(self):
        self.runtime.close()
        self.assertTrue(self.runtime.wait_closed(12))

    def _wait(self, request):
        deadline = monotonic() + 12
        while monotonic() < deadline:
            if reply := self.runtime.poll(request):
                return reply
            sleep(0.005)
        self.fail(f"No reply to {request.job_id}")

    def test_spawn_ex_returns_original_perspective_after_pass_and_resolves_terminal(self):
        profile = resolve_profile("ex", "very_easy")
        positions = (
            parse_legacy_board(".WB#\n####\n####\n####", side_to_move=Cell.WHITE),
            parse_legacy_board("B...\n....\n....\n....", victory=Victory.LEAST),
        )
        for position in positions:
            request = SearchRequest(SearchKind.ANALYSIS, "match", 0, 0, position, profile, 0, position.side_to_move)
            self.assertTrue(self.runtime.submit(request))
            reply = self._wait(request)
            self.assertEqual(reply.request, request)
            self.assertEqual(reply.status, "complete")
            self.assertIs(reply.result.perspective, position.side_to_move)
            if position.side_to_move is Cell.WHITE:
                self.assertIs(reply.result.passed, Cell.WHITE)
                self.assertEqual(reply.result.candidates[0].move, (0, 0))
                self.assertEqual(reply.result.candidates[0].score, -3)
            else:
                self.assertIs(reply.terminal.winner, Cell.WHITE)
                self.assertEqual(reply.result.score, 1)
                self.assertEqual(reply.result.candidates, ())

    def test_real_ex_reply_waiting_for_animation_is_discarded_on_pause_and_resume(self):
        game = GameSession.start(settings=MatchSettings(white=AiSeatConfig.choose("ex", "very_easy")))
        game.submit_move(_first_move(game.latest.position))
        token = game.animation_token
        history = game.history
        deadline = monotonic() + 8
        while game.ai_reply is None and monotonic() < deadline:
            game.update(self.runtime)
            sleep(0.005)
        self.assertIsNotNone(game.ai_reply)
        self.assertEqual(game.ai_reply.status, "complete")
        self.assertIsNotNone(token)
        self.assertEqual(game.animation_token, token)
        self.assertEqual(game.history, history)

        game.pause()
        game.resume()
        self.assertIsNone(game.ai_reply)
        self.assertEqual(game.finish_animation(token), ())
        self.assertEqual(game.history, history)
        deadline = monotonic() + 8
        while game.history == history and monotonic() < deadline:
            game.update(self.runtime)
            sleep(0.005)
        self.assertEqual(sum(isinstance(event, MoveApplied) for event in game.events), 2)
        self.assertEqual(game.history[:len(history)], history)
        self.assertEqual(game.latest.position.side_to_move, Cell.BLACK)

    def test_game_search_preempts_analysis_and_waits_for_native_cleanup(self):
        started, cleaned = Event(), Event()
        position = initial_position()
        native = resolve_profile("egaroucid", "easy")
        analysis = SearchRequest(SearchKind.ANALYSIS, "study", 0, 0, position, native, 0, Cell.BLACK)
        game = SearchRequest(SearchKind.GAME, "match", 0, 0, position, native, 0, Cell.BLACK)

        def search(position, profile, *, cancelled, bridge, deadline, scoring_id, checkpoint_cutoff):
            if not started.is_set():
                started.set()
                limit = monotonic() + 5
                while not cancelled() and monotonic() < limit:
                    sleep(0.005)
                cleaned.set()
            elif not cleaned.is_set():
                raise AssertionError("Previous native process still occupies the slot.")
            result = _reply(game).result
            return result

        with patch("reversi_ex.ai.native.search_native", side_effect=search):
            self.runtime.submit(analysis)
            self.assertTrue(started.wait(5))
            self.runtime.submit(game)
            self.assertEqual(self._wait(analysis).status, "preempted")
            self.assertEqual(self._wait(game).status, "complete")

    def test_game_preempts_full_study_and_study_retries_only_the_interrupted_node(self):
        study = parse_standard_transcript("f5d6")
        study.set_analysis_config(AnalysisConfig.choose("ex", "very_easy", visible=True))
        analysis = StudyAnalysis(study, self.runtime)
        game = GameSession.start(
            settings=MatchSettings(black=AiSeatConfig.choose("ex", "very_easy"), white=None), animate=False,
        )
        second_node_active = Event()
        started = []
        run_ex = self.runtime._run_ex

        def run_after_game_is_queued(job, resolution):
            request = job.request
            started.append(request)
            if request.kind is SearchKind.FULL_ANALYSIS and request.node_id == 1 and not second_node_active.is_set():
                # Control the ordering at the shared slot; run the real EX workers below.
                second_node_active.set()
                if not job.stopped.wait(5):
                    raise AssertionError("The game did not preempt the active full-study job.")
            return run_ex(job, resolution)

        with patch.object(self.runtime, "_run_ex", side_effect=run_after_game_is_queued):
            analysis.start_full()
            deadline = monotonic() + 8
            while analysis.progress == (0, 3) and monotonic() < deadline:
                analysis.update()
                sleep(0.005)
            self.assertEqual(analysis.progress, (1, 3))
            self.assertTrue(second_node_active.wait(5))
            game.update(self.runtime)
            deadline = monotonic() + 8
            while (analysis.full_pending or game.latest.last_move is None) and monotonic() < deadline:
                analysis.update()
                game.update(self.runtime)
                sleep(0.005)

        self.assertIsNotNone(game.latest.last_move)
        self.assertEqual(analysis.progress, (3, 3))
        self.assertEqual(tuple(entry.node_id for entry in analysis.evaluations), (0, 1, 2))
        self.assertFalse(analysis.issues)
        self.assertEqual([(request.kind, request.node_id) for request in started], [
            (SearchKind.FULL_ANALYSIS, 0), (SearchKind.FULL_ANALYSIS, 1), (SearchKind.GAME, 0),
            (SearchKind.FULL_ANALYSIS, 1), (SearchKind.FULL_ANALYSIS, 2),
        ])
        self.assertNotEqual(started[1].job_id, started[3].job_id)

    def test_standard_game_plays_to_completion_with_real_spawn_ex_and_rematches(self):
        position = initial_position()
        game = GameSession.start(
            position, settings=MatchSettings(white=AiSeatConfig.choose("ex", "very_easy")),
            match_id="standard-ex-regression", animate=False,
        )
        deadline = monotonic() + 30
        while game.phase is MatchPhase.ACTIVE and monotonic() < deadline:
            if game.can_move:
                game.submit_move(_first_move(game.latest.position))
            else:
                game.update(self.runtime)
                if game.ai_reply is not None:
                    self.fail(f"EX left the game awaiting a move: {game.ai_reply}")
                sleep(0.005)
        self.assertEqual(game.phase, MatchPhase.FINISHED)
        self.assertGreater(sum(isinstance(event, MoveApplied) for event in game.events), 50)
        self.assertIsNotNone(game.reward)
        self.assertEqual(game.show_first().position, position)
        self.assertIsNotNone(game.show_latest().result)
        self.assertEqual(game.rematch().latest.position, position)

    @unittest.skipUnless(os.getenv("REVERSI_EX_NATIVE_BRIDGE_TEST") == "1", "needs the pinned Generic build")
    def test_native_turn_and_ex_analysis_use_their_selected_engines(self):
        game = GameSession.start(
            settings=MatchSettings(
                black=AiSeatConfig.choose("ex", "very_easy"), white=AiSeatConfig.choose("egaroucid", "easy"),
                analysis=AnalysisConfig.choose("ex", "very_easy"),
            ),
            animate=False,
        )
        deadline = monotonic() + 15
        while game.latest.sequence < 2 and monotonic() < deadline:
            game.update(self.runtime)
            if game.ai_reply is not None and game.ai_reply.status != "native_preparing":
                self.fail(f"Selected engine did not play: {game.ai_reply}")
            sleep(0.005)
        self.assertEqual([event.color for event in game.events], [Cell.BLACK, Cell.WHITE])
        game.pause()
        analysis = game.request_analysis(self.runtime)
        while game.analysis_reply is None and monotonic() < deadline:
            game.update(self.runtime)
            sleep(0.005)
        self.assertEqual(game.analysis_reply.request, analysis)
        self.assertEqual(game.analysis_reply.result.value_kind, "ex_points")
        self.assertEqual(game.latest.sequence, 2)
