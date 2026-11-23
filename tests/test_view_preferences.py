from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from reversi_ex.storage.json_files import read_json, write_json
from reversi_ex.storage.view_preferences import MotionMode, ViewPreferences, load_view_preferences, save_view_preferences


class ViewPreferencesTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.path = Path(directory) / "settings" / "view.json"

    def test_missing_file_uses_defaults_without_creating_it(self):
        prefs = load_view_preferences(self.path)
        self.assertEqual(prefs, ViewPreferences())
        self.assertEqual(prefs.motion, MotionMode.NORMAL)
        self.assertFalse(prefs.show_match_analysis)
        self.assertTrue(prefs.show_study_analysis)
        self.assertFalse(self.path.exists())

    def test_all_options_round_trip_in_versioned_utf8_json(self):
        bindings = {"history_next": "right", "解析停止": "escape"}
        prefs = ViewPreferences(
            language="en", volume=0, motion="fast", reduce_motion=True, text_scale=1.25,
            show_match_analysis=True, show_study_analysis=False, key_bindings=bindings, show_info_panel=False,
        )
        bindings["history_next"] = "left"
        save_view_preferences(self.path, prefs)
        data = read_json(self.path)
        self.assertEqual((data["type"], data["schema_version"]), ("view_preferences", 1))
        self.assertIn("解析停止", self.path.read_text(encoding="utf-8"))
        self.assertEqual(load_view_preferences(self.path), prefs)
        self.assertEqual(prefs.key_bindings["history_next"], "right")
        self.assertIs(prefs.motion, MotionMode.FAST)

    def test_invalid_existing_files_are_rejected_without_modification(self):
        save_view_preferences(self.path, ViewPreferences())
        valid = read_json(self.path)
        invalid = (
            {"type": "study"}, {"schema_version": 2}, {"schema_version": True}, {"language": "de"},
            {"volume": True}, {"volume": -0.1}, {"volume": 2}, {"motion": "warp"},
            {"reduce_motion": "false"}, {"text_scale": 0.8}, {"show_match_analysis": 1},
            {"show_study_analysis": None}, {"key_bindings": ["a"]}, {"key_bindings": {"pause": " "}},
            {"show_info_panel": 1}, {"unknown": 1},
        )
        for change in invalid:
            with self.subTest(change=change):
                write_json(self.path, valid | change)
                with self.assertRaises(ValueError):
                    load_view_preferences(self.path)
                self.assertEqual(read_json(self.path), valid | change)
        self.path.write_text("{incomplete", encoding="utf-8")
        with self.assertRaises(ValueError):
            load_view_preferences(self.path)

    def test_failed_replace_preserves_previous_valid_snapshot(self):
        original = ViewPreferences()
        save_view_preferences(self.path, original)
        with patch("reversi_ex.storage.json_files.os.replace", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                save_view_preferences(self.path, replace(original, language="en"))
        self.assertEqual(load_view_preferences(self.path), original)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
