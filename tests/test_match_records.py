from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from reversi_ex.ai.profiles import EX_ENGINE_VERSION, EX_PROFILE_VERSION, DifficultyId, EngineId, legacy_ex_profile
from reversi_ex.ai.runtime import SearchKind
from reversi_ex.application.configuration import AiSeatConfig, AnalysisConfig, MatchSettings, ModeSetup
from reversi_ex.application.game import DungeonSource, GameSession, MatchPhase, StudySource
from reversi_ex.application.match import AiConfigurationChanged, MatchEnded, MoveApplied
from reversi_ex.application.rewards import ExpReward, RewardOutcome, match_reward
from reversi_ex.domain import Cell, DiscCounts, IllegalMove, MatchResult, Mode, Victory, initial_position, legal_moves
from reversi_ex.storage.json_files import read_json, write_json
from reversi_ex.storage.legacy_board import parse_legacy_board
from reversi_ex.storage.match_records import (
    ExpLedger, hidden_match_archives, hide_match_archive, load_match, load_match_by_id, load_mode_setups, match_from_dict,
    match_record_path, match_to_dict, restore_match_archive, save_match, save_mode_setups, visible_match_archives,
)


class MatchRecordTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_archive_visibility_does_not_remove_authoritative_records_or_checkpoints(self):
        source = GameSession.start(initial_position(), match_id="parent-sandbox", mode=Mode.SANDBOX, animate=False)
        source.submit_move((3, 2))
        source.show_first()
        trial = source.retry_from_displayed(match_id="child-sandbox")
        archive = match_record_path(self.root, source.match_id)
        child_archive = match_record_path(self.root, trial.match_id)
        slot = self.root / "match.json"
        save_match(archive, source)
        save_match(child_archive, trial)
        save_match(slot, source)
        with self.assertRaisesRegex(ValueError, "needed to continue play"):
            hide_match_archive(self.root, source.match_id)
        self.assertEqual(set(visible_match_archives(self.root)), {archive, child_archive})
        slot.write_text("{", encoding="utf-8")
        with self.assertRaises(ValueError):
            hide_match_archive(self.root, source.match_id)
        self.assertEqual(set(visible_match_archives(self.root)), {archive, child_archive})
        slot.unlink()

        hide_match_archive(self.root, source.match_id)
        hide_match_archive(self.root, source.match_id)
        self.assertEqual(visible_match_archives(self.root), (child_archive,))
        restored = load_match_by_id(self.root, trial.match_id)
        self.assertEqual(restored.trial_parent, trial.trial_parent)
        self.assertEqual(load_match_by_id(self.root, restored.trial_parent.match_id).history, source.history)
        self.assertEqual(hidden_match_archives(self.root), (archive,))
        marker = archive.with_suffix(".hidden")
        original_marker = read_json(marker)
        write_json(marker, original_marker | {"match_id": trial.match_id})
        with self.assertRaisesRegex(ValueError, "another match"):
            restore_match_archive(self.root, source.match_id)
        self.assertTrue(marker.exists())
        write_json(marker, original_marker)
        restore_match_archive(self.root, source.match_id)
        restore_match_archive(self.root, source.match_id)
        self.assertFalse(marker.exists())
        self.assertEqual(hidden_match_archives(self.root), ())
        self.assertEqual(set(visible_match_archives(self.root)), {archive, child_archive})
        self.assertEqual(load_match_by_id(self.root, source.match_id).history, source.history)
        with self.assertRaises(FileNotFoundError):
            hide_match_archive(self.root, "missing")

    def test_match_restores_profiles_cursor_revision_and_events_without_search(self):
        game = GameSession.start(
            settings=MatchSettings(
                white=AiSeatConfig.choose("egaroucid", "hard"),
                analysis=AnalysisConfig.choose("ex", "master"),
            ),
            match_id="保存対局",
        )
        game.submit_move((3, 2))
        game.change_ai(Cell.WHITE, AiSeatConfig.choose("ex", "easy"))
        game.change_analysis(AnalysisConfig.choose("egaroucid", "very_hard", visible=True))
        game.show_previous()
        game.pause()
        path = self.root / "対局.json"
        save_match(path, game)
        with patch("reversi_ex.ai.runtime.SearchRuntime.submit", side_effect=AssertionError("search during replay")):
            loaded = load_match(path)
        self.assertEqual(loaded.match_id, game.match_id)
        self.assertEqual(loaded.initial_position, game.initial_position)
        self.assertEqual(loaded.initial_settings, game.initial_settings)
        self.assertEqual(loaded.settings, game.settings)
        self.assertEqual(loaded.analysis_revision, 1)
        self.assertEqual(loaded.controller_revision(Cell.WHITE), 1)
        self.assertEqual(loaded.phase, MatchPhase.PAUSED)
        self.assertEqual(loaded.displayed.sequence, 1)
        self.assertEqual(loaded.latest.sequence, 2)
        self.assertEqual(loaded.history, game.history)
        self.assertIsNone(loaded.animation_token)
        self.assertEqual(match_to_dict(match_from_dict(match_to_dict(game))), match_to_dict(game))

    def test_rejects_future_schema_and_inconsistent_recorded_rules_or_settings(self):
        game = GameSession.start()
        game.submit_move((3, 2))
        game.change_ai(Cell.WHITE, AiSeatConfig.choose("ex", "hard"))
        record = match_to_dict(game)
        for transform in (
            lambda data: data.update(schema_version=4),
            lambda data: data.update(rules_id="unknown"),
            lambda data: data.update(display_sequence=True),
            lambda data: data.update(phase="finished"),
            lambda data: data.update(reward={"exp": 999}),
            lambda data: data["controller_revisions"].update(white=4),
            lambda data: data["events"][0]["move"].update(captures=[]),
            lambda data: data["events"][1].update(controller_revision=3),
            lambda data: data["events"][1]["before"].update(budget_ms=70),
        ):
            with self.subTest(transform=transform):
                corrupted = deepcopy(record)
                transform(corrupted)
                with self.assertRaises(ValueError):
                    match_from_dict(corrupted)
        self.assertEqual(match_to_dict(game), record)

    def test_engine_less_master_requires_explicit_old_ex_provenance(self):
        settings = MatchSettings(white=AiSeatConfig.choose("ex", "master"))
        record = match_to_dict(GameSession.start(settings=settings))
        for key in ("initial_settings", "current_settings"):
            record[key]["white"] = {"difficulty_id": "master"}
        with self.assertRaises(ValueError):
            match_from_dict(record)
        record["origin"] = "legacy_ex"
        loaded = match_from_dict(record)
        self.assertEqual(loaded.settings.white.profile.engine_id, EngineId.EX)
        self.assertEqual(loaded.settings.white.profile.difficulty_id, DifficultyId.MASTER)
        self.assertEqual(loaded.settings.white.profile.engine_version, "ex-v1")
        self.assertEqual(match_from_dict(match_to_dict(loaded)).settings, loaded.settings)

    def test_engine_less_very_hard_keeps_historical_profile_until_new_play(self):
        record = match_to_dict(GameSession.start())
        for key in ("initial_settings", "current_settings"):
            record[key]["white"] = {"difficulty_id": "very_hard", "budget_ms": 2713}
        record["origin"] = "legacy_ex"
        loaded = match_from_dict(record, animate=False)
        old = loaded.settings.white.profile
        self.assertEqual(old, replace(legacy_ex_profile("very_hard"), budget_ms=2713))
        self.assertFalse(loaded.events)
        with self.assertRaises(IllegalMove):
            loaded.submit_move((0, 0))
        self.assertFalse(loaded.events)
        events = loaded.submit_move(legal_moves(loaded.latest.position)[0].coordinate)
        upgraded = loaded.settings.white.profile
        self.assertEqual((upgraded.engine_version, upgraded.profile_version, upgraded.level, upgraded.budget_ms),
                         (EX_ENGINE_VERSION, EX_PROFILE_VERSION, 12, 2713))
        self.assertEqual(events[0], AiConfigurationChanged(loaded.match_id, 1, Cell.WHITE, AiSeatConfig(old),
                                                           AiSeatConfig(upgraded), 1))
        self.assertIsInstance(events[1], MoveApplied)
        self.assertEqual(match_from_dict(match_to_dict(loaded)).events, loaded.events)

    def test_reopening_does_not_record_upgrades_until_live_game_request(self):
        old_black = AiSeatConfig(replace(legacy_ex_profile("master", engine_version="ex-v2"), budget_ms=10000))
        old_white = AiSeatConfig(legacy_ex_profile("very_hard", engine_version="ex-v2"))
        old_analysis = AnalysisConfig(legacy_ex_profile("normal", engine_version="ex-v2"))
        settings = MatchSettings(old_black, old_white, old_analysis)
        opening = initial_position(Mode.CORNER_WALLS, 7, 9, victory=Victory.LEAST)
        original = GameSession.restore(
            "old", opening, (), initial_settings=settings, analysis=old_analysis, analysis_revision=3,
            display_sequence=0, phase=MatchPhase.PAUSED, mode=Mode.CORNER_WALLS,
        )
        saved = match_to_dict(original)
        loaded = match_from_dict(saved)
        runtime = unittest.mock.Mock()
        runtime.poll.return_value = None
        self.assertEqual(match_to_dict(loaded), saved)
        loaded.activate()
        loaded.show_latest()
        self.assertEqual(loaded.update(runtime), ())
        runtime.submit.assert_not_called()
        self.assertEqual(loaded.request_analysis(runtime).profile.engine_version, EX_ENGINE_VERSION)
        self.assertEqual(loaded.analysis_revision, 4)
        self.assertEqual(loaded.settings.black, old_black)
        self.assertFalse(loaded.events)
        loaded.resume()
        runtime.reset_mock()
        events_at_submit = []

        def submit(request):
            events_at_submit.append(loaded.events)
            return True

        runtime.submit.side_effect = submit
        events = loaded.update(runtime)
        self.assertEqual(events_at_submit, [events])
        self.assertEqual([event.color for event in events], [Cell.BLACK, Cell.WHITE])
        self.assertEqual([event.before for event in events], [old_black, old_white])
        request = runtime.submit.call_args.args[0]
        self.assertEqual((request.kind, request.profile.engine_version, request.profile.budget_ms),
                         (SearchKind.GAME, EX_ENGINE_VERSION, 10000))
        self.assertEqual((request.node_id, request.position_revision, request.settings_revision), (2, 0, 1))
        self.assertEqual(request.position, opening)
        self.assertEqual(loaded.update(runtime), ())
        persisted = match_from_dict(match_to_dict(loaded))
        self.assertEqual(persisted.initial_settings, settings)
        self.assertEqual(persisted.events, events)
        persisted.show_first()
        runtime.reset_mock()
        self.assertEqual(persisted.update(runtime), ())
        runtime.submit.assert_not_called()

    def test_new_game_migrates_preset_but_keeps_explicit_legacy_customization(self):
        preset = legacy_ex_profile("master", engine_version="ex-v2")
        custom = replace(legacy_ex_profile("very_hard", engine_version="ex-v2"), level=7)
        unknown = replace(preset, engine_version="future-ex-version")
        for profile in (custom, unknown):
            with self.subTest(profile=profile):
                game = GameSession.start(settings=MatchSettings(AiSeatConfig(profile), AiSeatConfig(preset)))
                self.assertEqual(game.initial_settings.black.profile, profile)
                self.assertEqual(game.initial_settings.white.profile.engine_version, EX_ENGINE_VERSION)
                self.assertFalse(game.events)

    def test_extended_match_provenance_round_trips_and_stays_with_the_board(self):
        path = self.root / "match.json"
        position = initial_position(Mode.NORMAL, 9, 11, victory=Victory.LEAST)
        dungeon = GameSession.start(
            position, mode=Mode.DUNGEON, dungeon_source=DungeonSource(123, "grid", "fixture-v1"),
        )
        save_match(path, dungeon)
        loaded = load_match(path)
        self.assertEqual(loaded.dungeon_source, dungeon.dungeon_source)
        self.assertEqual(loaded.initial_position, position)
        corrupted = read_json(path)
        corrupted["dungeon_source"]["seed"] = True
        with self.assertRaises(ValueError):
            match_from_dict(corrupted)

        trial = GameSession.start_trial(position, settings=MatchSettings(white=None))
        trial.submit_move(legal_moves(position)[0].coordinate)
        trial.show_first()
        child = trial.retry_from_displayed()
        save_match(path, child)
        restored = load_match(path)
        self.assertEqual(restored.trial_parent, child.trial_parent)
        self.assertEqual(restored.history, child.history)
        corrupted = read_json(path)
        corrupted["trial_parent"]["match_id"] = restored.match_id
        with self.assertRaises(ValueError):
            match_from_dict(corrupted)

        study = GameSession.start(position, study_source=StudySource("study", 2, (2, 3)))
        save_match(path, study)
        self.assertEqual(load_match(path).study_source, study.study_source)

    def test_atomic_json_preserves_good_file_and_removes_temporary_file_on_replacement_failure(self):
        path = self.root / "対局.json"
        write_json(path, {"name": "棋譜"})
        with patch("reversi_ex.storage.json_files.os.replace", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                write_json(path, {"name": "新規"})
        self.assertEqual(read_json(path), {"name": "棋譜"})
        self.assertEqual(list(self.root.iterdir()), [path])

    def test_mode_settings_failed_write_keeps_selected_mode_and_independent_profiles_until_retry(self):
        path = self.root / "mode-setups.json"
        profiles = MatchSettings(
            black=AiSeatConfig.choose("egaroucid", "easy"),
            white=AiSeatConfig.choose("ex", "hard"),
            analysis=AnalysisConfig.choose("egaroucid", "master", visible=True, scoring_id="egaroucid_discs"),
        )
        setups = {
            Mode.NORMAL: ModeSetup(Mode.NORMAL, 8, 8, Victory.MOST, profiles),
            Mode.LEAST: ModeSetup.defaults(Mode.LEAST),
        }
        save_mode_setups(path, Mode.NORMAL, setups)
        with patch("reversi_ex.storage.json_files.os.replace", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                save_mode_setups(path, Mode.LEAST, setups)
        self.assertEqual(load_mode_setups(path), (Mode.NORMAL, setups))
        save_mode_setups(path, Mode.LEAST, setups)
        self.assertEqual(load_mode_setups(path), (Mode.LEAST, setups))

    def test_award_survives_reload_retry_and_rematch_with_final_difficulty(self):
        board = parse_legacy_board(".WB#\n####\n####\n####")
        game = GameSession.start(board, match_id="first")
        game.change_ai(Cell.WHITE, AiSeatConfig.choose("ex", "master"))
        game.submit_move((0, 0))
        self.assertEqual(game.reward.outcome, RewardOutcome.WIN)
        self.assertEqual(game.reward.exp, 240)
        path = self.root / "対局.json"
        save_match(path, game)
        ledger = ExpLedger(self.root / "EXP.json")
        with patch("reversi_ex.storage.match_records.write_json", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                ledger.award(game.reward)
        self.assertEqual(ledger.total, 0)
        self.assertTrue(ledger.award(game.reward))
        loaded = load_match(path)
        loaded.show_first()
        self.assertEqual(loaded.reward, game.reward)
        self.assertFalse(ledger.award(loaded.reward))
        self.assertTrue(ledger.contains(loaded.reward))
        self.assertEqual(ledger.total, 240)
        with self.assertRaises(ValueError):
            ledger.award(replace(loaded.reward, event_id="conflicting"))
        rematch = loaded.rematch(match_id="again")
        rematch.submit_move((0, 0))
        self.assertTrue(ledger.award(rematch.reward))
        self.assertEqual(ledger.total, 480)

    def test_concurrent_awards_keep_distinct_matches_and_deduplicate_retries(self):
        path = self.root / "EXP.json"
        first = ExpReward("first", "event-first", RewardOutcome.WIN, 80)
        second = ExpReward("second", "event-second", RewardOutcome.DRAW, 24)
        with ThreadPoolExecutor(max_workers=3) as executor:
            written = list(executor.map(ExpLedger(path).award, (first, second, first)))
        self.assertEqual(written.count(True), 2)
        self.assertEqual(ExpLedger(path).total, 104)

    def test_reward_formula_uses_area_rule_final_level_and_eligible_seats(self):
        board = initial_position(Mode.NORMAL, 21, 17, victory=Victory.LEAST)
        cases = (
            (Cell.BLACK, 186, RewardOutcome.WIN),
            (None, 26, RewardOutcome.DRAW),
            (Cell.WHITE, 0, RewardOutcome.LOSS),
        )
        for winner, exp, outcome in cases:
            ended = MatchEnded("example", 1, MatchResult(DiscCounts(10, 12), Victory.LEAST, winner))
            reward = match_reward(ended, board, MatchSettings())
            self.assertEqual((reward.exp, reward.outcome), (exp, outcome))
            self.assertIsNone(match_reward(ended, board, MatchSettings(white=None)))
            self.assertIsNone(match_reward(ended, board, MatchSettings(black=AiSeatConfig.choose("ex", "normal"))))
