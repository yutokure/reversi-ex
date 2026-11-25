from dataclasses import FrozenInstanceError, replace
import unittest

from reversi_ex.ai.profiles import (
    EX_ENGINE_VERSION, EX_NATIVE_PROFILE_VERSION, EX_NATIVE_VERSION, EX_PROFILE_VERSION, DifficultyId, EngineId,
    python_ex_profile, resolve_profile,
)


class EngineProfileTest(unittest.TestCase):
    def test_explicit_choices_resolve_all_twelve_initial_profiles(self):
        expected = (
            (DifficultyId.VERY_EASY, 100, 1, 100, 1, False),
            (DifficultyId.EASY, 200, 2, 200, 3, False),
            (DifficultyId.NORMAL, 400, 4, 400, 6, False),
            (DifficultyId.HARD, 1200, 6, 1200, 10, False),
            (DifficultyId.VERY_HARD, 2400, None, 2400, 18, True),
            (DifficultyId.MASTER, 6000, None, 3000, None, True),
        )
        fingerprints = set()
        self.assertEqual(tuple(row[0] for row in expected), tuple(DifficultyId))
        for difficulty, ex_budget, depth, native_budget, level, book in expected:
            with self.subTest(difficulty=difficulty):
                ex = resolve_profile("ex", difficulty.value)
                native = resolve_profile(EngineId.EGAROUCID, difficulty)
                self.assertEqual(
                    (ex.engine_id, ex.difficulty_id, ex.budget_ms, ex.level),
                    (EngineId.EX, difficulty, ex_budget, depth),
                )
                self.assertEqual(ex.search_mode, "depth_capped" if depth else "time_iterative")
                self.assertEqual((ex.book_enabled, ex.book_accuracy), (False, None))
                upper = difficulty in (DifficultyId.VERY_HARD, DifficultyId.MASTER)
                expected_version = ((EX_NATIVE_VERSION, EX_NATIVE_PROFILE_VERSION) if upper
                                    else (EX_ENGINE_VERSION, EX_PROFILE_VERSION))
                self.assertEqual((ex.engine_version, ex.profile_version), expected_version)
                self.assertEqual(
                    (native.engine_id, native.difficulty_id, native.budget_ms, native.level),
                    (EngineId.EGAROUCID, difficulty, native_budget, level),
                )
                self.assertEqual(native.search_mode, "level_capped" if level else "time_iterative")
                self.assertEqual((native.book_enabled, native.book_accuracy), (book, 0 if book else None))
                self.assertEqual(native.engine_version, "0c1b84ef12829b68b6d178deb35e2630e7ab5a18")
                self.assertEqual(native.profile_version, 1)
                for profile in (ex, native):
                    fingerprints.add(profile.fingerprint)
        self.assertEqual(len(fingerprints), 12)

    def test_historical_v3_can_keep_its_depth_limit_and_custom_budget(self):
        native = replace(resolve_profile("ex", "very_hard"), budget_ms=2000)
        historical = python_ex_profile(native)
        self.assertEqual((historical.level, historical.budget_ms, historical.engine_version), (12, 2000, "ex-v3"))
        self.assertNotEqual(native.fingerprint, historical.fingerprint)

    def test_fingerprint_tracks_effective_overrides_and_versions(self):
        profile = resolve_profile(EngineId.EGAROUCID, DifficultyId.MASTER)
        self.assertEqual(profile.fingerprint, resolve_profile("egaroucid", "master").fingerprint)
        for changes in (
            {"budget_ms": 2000},
            {"book_enabled": False},
            {"book_accuracy": 1},
            {"search_mode": "level_capped"},
            {"level": 10},
            {"profile_version": 2},
            {"engine_version": "other-engine-build"},
        ):
            with self.subTest(changes=changes):
                self.assertNotEqual(profile.fingerprint, replace(profile, **changes).fingerprint)
        with self.assertRaises(FrozenInstanceError):
            profile.budget_ms = 2000

    def test_unknown_engine_or_difficulty_does_not_select_another_profile(self):
        with self.assertRaises(ValueError):
            resolve_profile("auto", "master")
        with self.assertRaises(ValueError):
            resolve_profile("ex", "legendary")
