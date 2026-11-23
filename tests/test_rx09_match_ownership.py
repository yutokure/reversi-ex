import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from reversi_ex.ai.result import Candidate, EngineResult
from reversi_ex.ai.runtime import SearchReply, _prepare
from reversi_ex.application.configuration import AiSeatConfig, AnalysisConfig, MatchSettings
from reversi_ex.application.game import DungeonSource, GameSession, MatchPhase, StudySource
from reversi_ex.domain import Cell, Mode, initial_position, legal_moves
from reversi_ex.generation import DungeonAttempt, DungeonProvenance
from reversi_ex.storage.json_files import read_json, write_json
from reversi_ex.storage.legacy_board import parse_legacy_board
from reversi_ex.storage.match_records import load_match, load_match_by_id, match_record_path, save_match


class ControlledRuntime:
    def __init__(self):
        self.requests = []
        self.cancelled = []
        self.readiness = None
        self.preparation = []

    def prepare_native(self, request):
        self.preparation.append(request)
        return self.readiness

    def submit(self, request):
        self.requests.append(request)
        return True

    def cancel(self, request):
        self.cancelled.append(request)

    def poll(self, request):
        return None


def reply_for(request):
    move = legal_moves(request.position)[0].coordinate
    return SearchReply(request, "complete", EngineResult(
        (Candidate(move, 1),), "ex_points", request.side_to_move,
        "ex_pt_v1_most", "search", "complete", 1,
    ))


class MatchOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))

    def test_foreground_suspend_discards_a_buffered_move_and_callback(self):
        game = GameSession.start()
        runtime = ControlledRuntime()
        game.submit_move((3, 2))
        token = game.animation_token
        game.update(runtime)
        request, = runtime.requests
        old_reply = reply_for(request)
        self.assertEqual(game.accept_ai_reply(old_reply), ())
        self.assertIs(game.ai_reply, old_reply)
        history = game.history

        game.suspend()
        self.assertIs(game.phase, MatchPhase.ACTIVE)
        self.assertEqual(runtime.cancelled, [request])
        self.assertEqual(game.update(runtime), ())
        self.assertIsNone(game.request_analysis(runtime))
        self.assertEqual(game.finish_animation(token), ())
        game.activate()
        game.update(runtime)
        replacement = runtime.requests[-1]
        self.assertNotEqual(replacement.job_id, request.job_id)
        self.assertEqual(replacement.position, request.position)
        self.assertEqual(game.accept_ai_reply(old_reply), ())
        self.assertEqual(game.finish_animation(token), ())
        self.assertEqual(game.history, history)
        self.assertTrue(game.accept_ai_reply(reply_for(replacement)))

    def test_foreground_restore_respects_explicit_pause_and_historical_cursor(self):
        game = GameSession.start(settings=MatchSettings(white=None), animate=False)
        game.submit_move((3, 2))
        game.show_first()
        game.pause()
        game.suspend()
        game.activate()
        self.assertIs(game.phase, MatchPhase.PAUSED)
        self.assertEqual(game.displayed.sequence, 0)
        self.assertFalse(game.can_move)
        game.resume()
        self.assertFalse(game.can_move)
        game.show_latest()
        self.assertTrue(game.can_move)
        game.suspend()
        self.assertFalse(game.can_move)

    def test_native_warmup_rechecks_current_match_settings_and_analysis_cursor(self):
        settings = MatchSettings(white=AiSeatConfig.choose("egaroucid", "easy"),
                                 analysis=AnalysisConfig.choose("egaroucid", "master", visible=True))
        game = GameSession.start(settings=settings)
        game.submit_move((3, 2))
        runtime = ControlledRuntime()
        runtime.readiness = "native_preparing"
        game.update(runtime)
        self.assertEqual(runtime.requests, [])
        self.assertEqual(game.ai_reply.status, "native_preparing")
        self.assertEqual(game.analysis_reply.status, "native_preparing")
        match_preparation, analysis_preparation = runtime.preparation
        game.update(runtime)
        self.assertEqual(runtime.preparation, [match_preparation, analysis_preparation] * 2)

        game.change_ai(Cell.WHITE, AiSeatConfig.choose("ex", "hard"))
        game.show_first()
        self.assertEqual(runtime.cancelled, [match_preparation, analysis_preparation])
        runtime.readiness = "book_initialization_failed"
        game.update(runtime)
        self.assertEqual(runtime.requests, [])
        self.assertIsNone(game.ai_reply)
        self.assertEqual(game.analysis_reply.status, "book_initialization_failed")
        self.assertEqual(game.analysis_reply.request.position, game.initial_position)

        game.show_latest()
        runtime.readiness = None
        game.update(runtime)
        match, analysis = runtime.requests
        self.assertIs(match.profile, game.settings.white.profile)
        self.assertEqual(analysis.position, game.latest.position)
        self.assertEqual(analysis.settings_revision, game.analysis_revision)

    def test_match_native_analysis_checks_scoring_before_preparation_and_keeps_terminal_resolution(self):
        settings = MatchSettings(analysis=AnalysisConfig.choose("egaroucid", "easy", scoring_id="actual_discs"))
        game = GameSession.start(settings=settings)
        runtime = ControlledRuntime()
        runtime.readiness = "eval_initialization_failed"
        self.assertIsNone(game.request_analysis(runtime))
        self.assertEqual(game.analysis_reply.status, "unsupported")
        self.assertIn("scoring policy", game.analysis_reply.error)
        self.assertEqual(runtime.preparation, [])
        self.assertEqual(runtime.requests, [])
        self.assertEqual(game.settings, settings)

        game = GameSession.start(parse_legacy_board(".WB#\n####\n####\n####"), settings=settings, animate=False)
        game.submit_move((0, 0))
        request = game.request_analysis(runtime)
        self.assertEqual(runtime.preparation, [])
        self.assertIs(runtime.requests[-1], request)
        result = _prepare(request)
        self.assertIs(result.terminal.winner, Cell.BLACK)
        self.assertEqual(result.result.scoring_id, "actual_discs")

    def test_dungeon_fallback_trace_round_trips_with_unchanged_same_board_rematch(self):
        position = initial_position(Mode.NORMAL, 17, 13)
        attempt = DungeonAttempt(2897, "axis-gallery", "field", (17, 13), (7, 5), (), 17, ("fixture failure",), True)
        provenance = DungeonProvenance(2897, "fixture-v1", "mulberry32-v1", (attempt,))
        game = GameSession.start(position, mode=Mode.DUNGEON,
                                 dungeon_source=DungeonSource(2897, "axis-gallery", "fixture-v1", provenance))
        path = self.root / "match.json"
        save_match(path, game)
        data = read_json(path)
        restored = load_match(path)
        self.assertEqual(restored.dungeon_source.provenance, provenance)
        self.assertTrue(restored.dungeon_source.provenance.attempts[0].used_fallback)
        rematch = restored.rematch()
        self.assertIs(rematch.initial_position, restored.initial_position)
        self.assertEqual(rematch.dungeon_source, game.dungeon_source)
        data["dungeon_source"]["provenance"]["seed"] = 1
        write_json(path, data)
        with self.assertRaisesRegex(ValueError, "Generation trace does not match"):
            load_match(path)
        del data["dungeon_source"]["provenance"]
        write_json(path, data)
        self.assertIsNone(load_match(path).dungeon_source.provenance)

    def test_source_restore_uses_newest_valid_record_for_the_exact_id(self):
        source = GameSession.start(match_id="元対局/1")
        archive = match_record_path(self.root, source.match_id)
        save_match(archive, source)
        os.utime(archive, (1, 1))
        source.submit_move((3, 2))
        source.change_ai(Cell.WHITE, AiSeatConfig.choose("ex", "hard"))
        source.change_analysis(AnalysisConfig.choose("ex", "master", visible=True))
        source.show_first()
        source.pause()
        slot = self.root / "match.json"
        save_match(slot, source)

        loaded = load_match_by_id(self.root, source.match_id)
        self.assertEqual(loaded.history, source.history)
        self.assertEqual(loaded.settings, source.settings)
        self.assertEqual(loaded.displayed, source.displayed)
        self.assertIs(loaded.phase, MatchPhase.PAUSED)
        self.assertIsNone(loaded.animation_token)

        child = GameSession.start(study_source=StudySource("研究", 2, (3, 2)))
        save_match(slot, child)
        self.assertEqual(load_match_by_id(self.root, child.match_id).study_source, child.study_source)
        self.assertEqual(load_match_by_id(self.root, source.match_id).events, ())
        with self.assertRaises(FileNotFoundError):
            load_match_by_id(self.root, "missing")
        archive.write_text("{bad json", encoding="utf-8")
        with self.assertRaises(ValueError):
            load_match_by_id(self.root, source.match_id)
        save_match(archive, child)
        with self.assertRaisesRegex(ValueError, "ID does not match"):
            load_match_by_id(self.root, source.match_id)

    def test_terminal_result_export_uses_actual_mode_id_and_final_reward_even_in_history(self):
        board = parse_legacy_board(".WB#\n####\n####\n####")
        path = self.root / "match.json"
        for mode, settings, reason, exp in (
            (Mode.SANDBOX, MatchSettings(), "win", 240),
            (Mode.NORMAL, MatchSettings(white=None), "completed", 0),
        ):
            with self.subTest(reason=reason):
                game = GameSession.start(board, mode=mode, settings=settings)
                save_match(path, game)
                self.assertNotIn("result", read_json(path))
                if game.settings.white is not None:
                    game.change_ai(Cell.WHITE, AiSeatConfig.choose("ex", "master"))
                game.submit_move((0, 0))
                game.show_first()
                save_match(path, game)
                data = read_json(path)
                self.assertEqual(data["result"], {
                    "gameId": "exothello", "reason": reason, "mode": mode.value,
                    "match_id": game.match_id, "exp": exp,
                    "reward_event_id": game.reward.event_id if game.reward is not None else None,
                })
                self.assertEqual(load_match(path).history, game.history)
                data["result"]["match_id"] = "different-match"
                write_json(path, data)
                with self.assertRaisesRegex(ValueError, "Result export disagrees"):
                    load_match(path)
                del data["result"]
                write_json(path, data)
                restored = load_match(path)
                self.assertEqual(restored.reward, game.reward)
                self.assertEqual(restored.displayed, game.displayed)
