from contextlib import contextmanager
from multiprocessing import get_context
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import pygame

from reversi_ex.ai.result import Candidate, EngineResult
from reversi_ex.ai.runtime import SearchReply, _prepare
from reversi_ex.application.configuration import AiSeatConfig, AnalysisConfig, MatchSettings
from reversi_ex.application.game import DungeonSource, GameSession, MatchPhase, StudySource
from reversi_ex.domain import Cell, Mode, initial_position, legal_moves
from reversi_ex.generation import DungeonAttempt, DungeonProvenance
from reversi_ex.presentation.game import GameUI
from reversi_ex.storage import match_records
from reversi_ex.storage.json_files import read_json, write_json
from reversi_ex.storage.legacy_board import parse_legacy_board
from reversi_ex.storage.match_records import load_match, load_match_by_id, match_record_path, save_match
from reversi_ex.study import StudyDocument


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


def publish_trial(root, moves, channel, *, first):
    pygame.font.init()
    app = GameUI(ControlledRuntime(), root, start_home=True)
    app.skin.language_id = "en"
    app.load()
    archive = match_record_path(root, app.session.match_id)
    write = match_records.write_json
    lock = match_records._record_lock

    def pause_publication(path, record):
        if path == archive:
            channel.send("publishing")
            assert channel.recv() == "publish"
        write(path, record)

    def fail_award(reward):
        channel.send(("pending", reward))
        assert channel.recv() == "fail"
        raise OSError("EXP is unavailable")

    @contextmanager
    def report_lock(path):
        if path == archive:
            channel.send("locking")
        with lock(path):
            yield

    channel.send(("ready", app.session.match_id))
    assert channel.recv() == "finish"
    if first:
        with patch.object(match_records, "write_json", pause_publication), patch.object(app.ledger, "award", fail_award):
            for move in moves:
                app.play_square(move)
                app.skip_animation()
    else:
        with patch.object(match_records, "_record_lock", report_lock):
            for move in moves:
                app.play_square(move)
                app.skip_animation()
    channel.send(("done", app.session.events, app.session.reward, app.notice))
    channel.close()


class MatchOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))

    def test_stale_sandbox_edit_preserves_final_archive_for_cold_continue(self):
        pygame.font.init()
        opening = parse_legacy_board(".WB#\n####\n####\n####")
        stale = GameUI(ControlledRuntime(), self.root)
        stale.open_editor()
        draft = stale.editor.draft
        draft.edit_displayed(opening)
        draft.set_starting_color(None)
        self.assertTrue(draft.undo())
        stale.play_editor_trial(draft.begin_trial())
        trial = stale.session
        stale.save()
        saved_draft = draft.state, draft.can_undo, draft.can_redo

        winner = GameUI(ControlledRuntime(), self.root, start_home=True)
        winner.load()
        winner.play_square((0, 0))
        final = winner.session
        self.assertIs(final.phase, MatchPhase.FINISHED)
        self.assertEqual(winner.ledger.total, final.reward.exp)

        slot = self.root / "match.json"
        original_slot = slot.read_bytes()
        stale.save()
        self.assertEqual(slot.read_bytes(), original_slot)
        stale.edit_match_position()
        cold = GameUI(ControlledRuntime(), self.root, start_home=True)
        cold.load()
        self.assertTrue(cold.has_match, cold.notice)
        self.assertEqual(cold.session.history, final.history)
        self.assertEqual(cold.ledger.total, final.reward.exp)
        self.assertFalse(stale.in_editor)
        self.assertIs(stale.session, trial)
        self.assertEqual((draft.state, draft.can_undo, draft.can_redo), saved_draft)
        save_match(slot, GameSession.start())
        stale.load()
        self.assertEqual(stale.session.history, final.history)
        self.assertIs(stale.editor.draft, draft)

    def test_processes_contend_for_terminal_publication_before_exp_can_be_written(self):
        pygame.font.init()
        opening = parse_legacy_board(".WB#\n####\nBW.#\n####")
        trial = GameSession.start(opening, mode=Mode.SANDBOX, animate=False)
        GameUI(ControlledRuntime(), self.root, session=trial).save()
        ctx = get_context("spawn")

        def start(moves, *, first):
            parent, child = ctx.Pipe()
            process = ctx.Process(target=publish_trial, args=(self.root, moves, child), kwargs={"first": first})
            process.start()
            child.close()

            def stop():
                parent.close()
                if process.is_alive():
                    process.terminate()
                process.join(5)
                process.close()

            self.addCleanup(stop)
            self.assertEqual(receive(parent), ("ready", trial.match_id))
            return parent, process

        def receive(channel):
            self.assertTrue(channel.poll(12), "Timed out waiting for the other app")
            return channel.recv()

        a, first = start(((0, 0), (2, 2)), first=True)
        b, second = start(((2, 2), (0, 0)), first=False)
        a.send("finish")
        self.assertEqual(receive(a), "publishing")
        b.send("finish")
        self.assertEqual(receive(b), "locking")
        self.assertFalse(b.poll(0.25), "Competing write escaped the held archive lock")
        a.send("publish")
        state, pending_reward = receive(a)
        self.assertEqual(state, "pending")
        state, different_events, same_reward, error = receive(b)
        self.assertEqual(state, "done")
        self.assertEqual(pending_reward, same_reward)
        self.assertIn("different final history", error)
        archive = match_record_path(self.root, trial.match_id)
        published = load_match(archive)
        self.assertNotEqual(published.events, different_events)
        self.assertEqual(published.reward, pending_reward)

        stale = GameUI(ControlledRuntime(), self.root, session=trial)
        stale.edit_match_position()
        self.assertFalse(stale.in_editor)
        self.assertEqual(stale.ledger.total, 0)
        self.assertEqual(load_match(archive).events, published.events)
        reader = GameUI(ControlledRuntime(), self.root, start_home=True)
        reader.open_saved_record(self.root / "match.json")
        self.assertTrue(reader.in_study)
        self.assertEqual(reader.study.mainline[-1].position, published.latest.position)
        self.assertEqual(reader.ledger.total, 0)
        a.send("fail")
        state, first_events, reward, error = receive(a)
        self.assertEqual((state, first_events, reward), ("done", published.events, pending_reward))
        self.assertIn("EXP is unavailable", error)
        for process in (first, second):
            process.join(5)
            self.assertEqual(process.exitcode, 0)

        cold = GameUI(ControlledRuntime(), self.root, start_home=True)
        with patch.object(cold.ledger, "award", side_effect=OSError("EXP is still unavailable")):
            cold.load()
            self.assertTrue(cold.in_home)
            self.assertFalse(cold.has_match)
        cold.load()
        self.assertEqual(cold.session.events, first_events)
        self.assertEqual(cold.ledger.total, pending_reward.exp)
        self.assertFalse(cold.ledger.award(pending_reward))

    def test_failed_first_archive_publication_cannot_award_and_save_can_retry(self):
        pygame.font.init()
        trial = GameSession.start(parse_legacy_board(".WB#\n####\n####\n####"), mode=Mode.SANDBOX, animate=False)
        app = GameUI(ControlledRuntime(), self.root, session=trial)
        app.save()
        archive = match_record_path(self.root, trial.match_id)
        checkpoint = archive.read_bytes()
        with patch("reversi_ex.storage.json_files.os.replace", side_effect=OSError("Archive unavailable")):
            app.play_square((0, 0))
            app.edit_match_position()
            self.assertFalse(app.in_editor)
            self.assertIs(app.session, trial)
            self.assertIn("Archive unavailable", app.notice)
            self.assertEqual(app.ledger.total, 0)
            self.assertEqual(archive.read_bytes(), checkpoint)

        app.save()
        self.assertEqual(app.ledger.total, trial.reward.exp)
        cold = GameUI(ControlledRuntime(), self.root, start_home=True)
        cold.load()
        self.assertEqual(cold.session.history, trial.history)
        self.assertEqual(cold.ledger.total, trial.reward.exp)

    def test_final_history_without_exp_allows_view_updates_and_resolves_research_source(self):
        pygame.font.init()
        settings = MatchSettings(white=None)
        trial = GameSession.start(
            parse_legacy_board(".WB#\n####\n####\n####"), mode=Mode.SANDBOX, animate=False, settings=settings,
        )
        stale = GameUI(ControlledRuntime(), self.root, session=trial)
        stale.save()
        archive = match_record_path(self.root, trial.match_id)
        study = StudyDocument.from_match(trial)

        winner = GameUI(ControlledRuntime(), self.root, start_home=True)
        winner.load()
        winner.play_square((0, 0))
        final = winner.session
        self.assertIsNone(final.reward)
        self.assertIs(load_match(archive).phase, MatchPhase.FINISHED)
        final.show_first()
        final.change_analysis(AnalysisConfig.choose("ex", "master", visible=True))
        winner.save()

        stale.edit_match_position()
        self.assertFalse(stale.in_editor)
        stale._open_study(study)
        stale.show_match()
        self.assertFalse(stale.in_study)
        self.assertEqual(stale.session.history, final.history)
        self.assertEqual(stale.session.displayed, final.displayed)
        self.assertEqual(stale.session.settings.analysis, final.settings.analysis)
        self.assertFalse((self.root / "exp.json").exists())

    def test_settled_missing_or_invalid_archive_rejects_held_terminal_and_slot(self):
        pygame.font.init()
        trial = GameSession.start(parse_legacy_board(".WB#\n####\n####\n####"), mode=Mode.SANDBOX, animate=False)
        app = GameUI(ControlledRuntime(), self.root, session=trial)
        app.play_square((0, 0))
        app.save()
        archive = match_record_path(self.root, trial.match_id)
        slot = self.root / "match.json"
        terminal_slot = slot.read_bytes()
        saved = read_json(archive)
        for damage in ("missing", "invalid", "schema", "id", "reward"):
            with self.subTest(damage=damage):
                if damage == "missing":
                    archive.unlink()
                elif damage == "invalid":
                    archive.write_text("{", encoding="utf-8")
                elif damage == "schema":
                    write_json(archive, saved | {"schema_version": 99})
                elif damage == "id":
                    save_match(archive, GameSession.start())
                else:
                    changed = GameSession.start(trial.initial_position, mode=trial.mode, match_id=trial.match_id,
                                                animate=False)
                    changed.change_ai(Cell.WHITE, AiSeatConfig.choose("ex", "hard"))
                    changed.submit_move((0, 0))
                    save_match(archive, changed)
                before = archive.read_bytes() if archive.exists() else None
                app.save()
                self.assertNotEqual(app.notice, "")
                self.assertEqual(slot.read_bytes(), terminal_slot)
                self.assertEqual(archive.read_bytes() if archive.exists() else None, before)
                cold = GameUI(ControlledRuntime(), self.root, start_home=True)
                cold.load()
                self.assertTrue(cold.in_home)
                self.assertFalse(cold.has_match)
                app._open_study(StudyDocument.from_match(trial))
                app.show_match()
                self.assertTrue(app.in_study)
                self.assertIs(app.session, trial)
                app.show_home()
                app.show_match()
                write_json(archive, saved)
        self.assertEqual(app.ledger.total, trial.reward.exp)

    def test_pending_terminal_slot_blocks_stale_save_and_missing_or_conflicting_archive(self):
        pygame.font.init()
        opening = parse_legacy_board(".WB#\n####\nBW.#\n####")
        trial = GameSession.start(opening, mode=Mode.SANDBOX, animate=False)
        stale = GameUI(ControlledRuntime(), self.root, session=trial)
        stale.save()
        study = StudyDocument.from_match(trial)
        winner = GameUI(ControlledRuntime(), self.root, start_home=True)
        winner.load()
        with patch.object(winner.ledger, "award", side_effect=OSError("EXP is unavailable")):
            winner.play_square((0, 0))
            winner.skip_animation()
            winner.play_square((2, 2))
            winner.skip_animation()
            winner.save()
        archive = match_record_path(self.root, trial.match_id)
        slot = self.root / "match.json"
        final = winner.session
        self.assertEqual(load_match(slot).events, final.events)
        original = archive.read_bytes()
        terminal_slot = slot.read_bytes()
        divergent = GameSession.start(opening, mode=Mode.SANDBOX, animate=False, match_id=trial.match_id)
        divergent.submit_move((2, 2))
        divergent.submit_move((0, 0))
        self.assertEqual(divergent.reward, final.reward)
        self.assertNotEqual(divergent.events, final.events)
        for replacement in (None, trial, divergent):
            with self.subTest(replacement=replacement):
                archive.unlink(missing_ok=True)
                if replacement is not None:
                    save_match(archive, replacement)
                before = archive.read_bytes() if archive.exists() else None
                stale.save()
                stale.edit_match_position()
                self.assertFalse(stale.in_editor)
                self.assertIs(stale.session, trial)
                cold = GameUI(ControlledRuntime(), self.root, start_home=True)
                cold.skin.language_id = "en"
                cold.load()
                self.assertTrue(cold.in_home)
                self.assertIn("final record is unavailable", cold.notice)
                cold._open_study(study)
                cold.show_match()
                self.assertTrue(cold.in_study)
                self.assertIn("source match is unavailable", cold.notice)
                self.assertEqual(slot.read_bytes(), terminal_slot)
                self.assertEqual(archive.read_bytes() if archive.exists() else None, before)
                self.assertFalse((self.root / "exp.json").exists())
        archive.write_bytes(original)
        cold = GameUI(ControlledRuntime(), self.root, start_home=True)
        cold.load()
        self.assertEqual(cold.session.events, final.events)
        self.assertEqual(cold.ledger.total, final.reward.exp)

    def test_continue_and_study_return_never_write_a_stale_terminal_view(self):
        pygame.font.init()
        for rewarded in (False, True):
            for from_study in (False, True):
                with self.subTest(rewarded=rewarded, from_study=from_study), TemporaryDirectory() as directory:
                    root = Path(directory)
                    trial = GameSession.start(
                        parse_legacy_board(".WB#\n####\n####\n####"), mode=Mode.SANDBOX, animate=False,
                        settings=MatchSettings() if rewarded else MatchSettings(white=None),
                    )
                    writer = GameUI(ControlledRuntime(), root, session=trial)
                    with patch.object(writer.ledger, "award", side_effect=OSError("EXP is unavailable")):
                        writer.play_square((0, 0))
                        writer.save()
                    archive = match_record_path(root, trial.match_id)
                    slot = root / "match.json"
                    reader = GameUI(ControlledRuntime(), root, start_home=True)
                    if from_study:
                        reader._open_study(StudyDocument.from_match(trial))
                    resolve = reader._resolve_match

                    def resolve_then_save(*args, **kwargs):
                        loaded = resolve(*args, **kwargs)
                        trial.show_first()
                        trial.change_analysis(AnalysisConfig.choose("ex", "master", visible=True))
                        with patch.object(writer.ledger, "award", side_effect=OSError("EXP is unavailable")):
                            writer.save()
                        return loaded

                    with patch.object(reader, "_resolve_match", side_effect=resolve_then_save):
                        (reader.show_match if from_study else reader.load)()
                    self.assertEqual(reader.session.events, trial.events)
                    self.assertEqual(archive.read_bytes(), slot.read_bytes())
                    saved = load_match(archive)
                    self.assertEqual(saved.displayed, trial.displayed)
                    self.assertEqual(saved.settings.analysis, trial.settings.analysis)
                    self.assertEqual(reader.ledger.total, trial.reward.exp if rewarded else 0)

    def test_validated_old_terminal_slot_can_be_inspected_and_settled_without_prior_publication(self):
        pygame.font.init()
        trial = GameSession.start(parse_legacy_board(".WB#\n####\n####\n####"), mode=Mode.SANDBOX, animate=False)
        trial.submit_move((0, 0))
        slot = self.root / "match.json"
        record = match_records.match_to_dict(trial)
        del record["result"]  # Schema 1 records written before the result export.
        write_json(slot, record)
        archive = match_record_path(self.root, trial.match_id)
        reader = GameUI(ControlledRuntime(), self.root, start_home=True)
        reader.open_saved_record(slot)
        self.assertTrue(reader.in_study)
        self.assertFalse(archive.exists())
        self.assertFalse((self.root / "exp.json").exists())
        cold = GameUI(ControlledRuntime(), self.root, start_home=True)
        cold.load()
        self.assertEqual(cold.session.events, trial.events)
        self.assertEqual(load_match(archive).events, trial.events)
        self.assertEqual(read_json(slot), record)
        self.assertEqual(cold.ledger.total, trial.reward.exp)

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
