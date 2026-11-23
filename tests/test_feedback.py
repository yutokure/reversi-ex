from dataclasses import replace
import unittest
from unittest.mock import Mock, patch
import wave

import pygame

from reversi_ex.application.game import GameSession
from reversi_ex.application.match import MoveApplied
from reversi_ex.domain import Cell, Mode, initial_position, legal_moves
from reversi_ex.domain.board import DIRECTIONS
from reversi_ex.presentation.audio import FeedbackController
from reversi_ex.presentation.motion import make_move_animation
from reversi_ex.storage.legacy_board import parse_legacy_board
from reversi_ex.storage.view_preferences import MotionMode


def _move_event(position):
    return MoveApplied("match", 1, position.side_to_move, legal_moves(position)[0])


def _wide_move():
    board = [["."] * 64 for _ in range(64)]
    for dx, dy in DIRECTIONS:
        for step in range(1, 17):
            board[31 + dy * step][31 + dx * step] = "B" if step == 16 else "W"
    position = parse_legacy_board("\n".join("".join(row) for row in board))
    move = next(move for move in legal_moves(position) if move.coordinate == (31, 31))
    return position, MoveApplied("wide", 1, Cell.BLACK, move)


class MoveAnimationTests(unittest.TestCase):
    def test_normal_timing_is_bounded_for_eight_long_capture_rays(self):
        position, event = _wide_move()
        self.assertEqual(len(event.move.flipped_indices), 120)
        animation = make_move_animation(event, 500)
        self.assertIs(animation.event, event)
        self.assertIn(animation.placement_ms, range(100, 141))
        self.assertIn(animation.flip_ms, range(180, 241))
        self.assertEqual(animation.delay((32, 32)), 0)
        self.assertEqual(animation.delay((33, 33)), 18)
        self.assertEqual(animation.delay((46, 46)), 108)
        self.assertEqual(animation.duration_ms, 428)
        self.assertFalse(animation.finished(927, position.topology))
        self.assertTrue(animation.finished(928, position.topology))

    def test_fast_reduced_none_and_research_timing(self):
        _, event = _wide_move()
        normal = make_move_animation(event, 0)
        fast = make_move_animation(event, 0, MotionMode.FAST)
        reduced = make_move_animation(event, 0, MotionMode.REDUCED)
        self.assertGreater(normal.duration_ms, fast.duration_ms)
        self.assertGreater(fast.duration_ms, reduced.duration_ms)
        self.assertEqual(reduced.placement_ms, 0)
        self.assertEqual(reduced.delay((46, 46)), 0)
        self.assertTrue(reduced.reduced)
        self.assertTrue(make_move_animation(event, 0, MotionMode.FAST, reduce_motion=True).reduced)
        for mode in (MotionMode.NORMAL, MotionMode.FAST, MotionMode.REDUCED):
            with self.subTest(mode=mode):
                live = make_move_animation(event, 0, mode)
                study = make_move_animation(event, 0, mode, research=True)
                self.assertLess(study.duration_ms, live.duration_ms)
        self.assertIsNone(make_move_animation(event, 0, MotionMode.NONE))
        self.assertIsNone(make_move_animation(event, 0, MotionMode.NONE, reduce_motion=True, research=True))

    def test_visual_completion_or_skip_preserves_committed_events_and_reward(self):
        position = parse_legacy_board(".WB#\n####\n####\n####")
        results = []
        for mode, skip in (
            (MotionMode.NORMAL, False), (MotionMode.NORMAL, True), (MotionMode.FAST, False),
            (MotionMode.REDUCED, False), (MotionMode.NONE, False),
        ):
            with self.subTest(mode=mode, skip=skip):
                session = GameSession.start(position, match_id="ending", mode=Mode.SANDBOX)
                event = session.submit_move((0, 0))[0]
                token = session.animation_token
                self.assertIsNotNone(token)
                animation = make_move_animation(event, 100, mode)
                if animation is not None and not skip:
                    self.assertTrue(animation.finished(100 + animation.duration_ms, position.topology))
                before = session.latest, session.events, session.reward
                self.assertIsNotNone(session.reward)
                self.assertEqual(session.finish_animation(token), ())
                self.assertIsNone(session.animation_token)
                self.assertEqual(session.finish_animation(token), ())
                self.assertEqual((session.latest, session.events, session.reward), before)
                results.append(before)
        self.assertEqual(results, [results[0]] * 5)


class AudioFeedbackTests(unittest.TestCase):
    def setUp(self):
        self.mixer = self.enterContext(patch("reversi_ex.presentation.audio.pygame.mixer"))
        self.mixer.get_init.return_value = (44100, -16, 2)
        self.place = Mock()
        self.flip = Mock()
        self.mixer.Sound.side_effect = (self.place, self.flip)
        self.feedback = FeedbackController(0.5)

    def test_large_move_starts_only_one_of_each_cue_at_the_expected_time(self):
        _, event = _wide_move()
        self.feedback.prepare()
        self.place.play.assert_not_called()
        self.flip.play.assert_not_called()
        self.feedback.start_move(event, 500, flip_delay_ms=120)
        self.feedback.update(619)
        self.place.play.assert_called_once_with()
        self.flip.play.assert_not_called()
        self.feedback.set_volume(0.25)
        self.feedback.update(620)
        self.feedback.update(950)
        self.feedback.start_move(event, 1000)
        self.place.play.assert_called_once_with()
        self.flip.play.assert_called_once_with()
        self.place.set_volume.assert_called_with(0.25)
        self.flip.set_volume.assert_called_with(0.25)
        self.assertEqual(self.mixer.Sound.call_count, 2)
        clips = []
        for call in self.mixer.Sound.call_args_list:
            clip = call.kwargs["file"]
            with wave.open(clip, "rb") as source:
                self.assertLess(source.getnframes() / source.getframerate(), 0.060)
                clips.append(source.readframes(source.getnframes()))
        self.assertNotEqual(clips[0], clips[1])
        self.assertTrue(all(any(samples) for samples in clips))

    def test_skip_and_mute_discard_the_pending_flip_without_replay(self):
        event = _move_event(initial_position())
        self.feedback.start_move(event, 100, flip_delay_ms=120)
        self.feedback.clear()
        self.feedback.update(220)
        self.feedback.start_move(event, 240)
        self.place.play.assert_called_once_with()
        self.flip.play.assert_not_called()
        self.place.stop.assert_called()
        self.feedback.start_move(replace(event, sequence=2), 300, flip_delay_ms=120)
        self.feedback.set_volume(0)
        self.feedback.start_move(replace(event, sequence=3), 400)
        self.feedback.set_volume(0.25)
        self.feedback.update(500)
        self.flip.play.assert_not_called()
        self.feedback.start_move(replace(event, sequence=4), 600)
        self.assertEqual(self.place.play.call_count, 3)
        self.flip.play.assert_called_once_with()

    def test_muted_and_unavailable_device_allow_moves_without_mixer_work(self):
        event = _move_event(initial_position())
        self.mixer.get_init.return_value = None
        self.mixer.init.side_effect = pygame.error("no device")
        self.feedback.set_volume(0)
        self.feedback.prepare()
        self.feedback.start_move(event, 100)
        self.mixer.init.assert_not_called()
        self.feedback.set_volume(0.5)
        self.feedback.start_move(replace(event, sequence=2), 200)
        self.feedback.start_move(replace(event, sequence=3), 300)
        self.mixer.init.assert_called_once_with()
        self.mixer.Sound.assert_not_called()
        self.mixer.get_init.return_value = (44100, -16, 2)
        self.feedback.start_move(replace(event, sequence=4), 400)
        self.place.play.assert_called_once_with()
        self.flip.play.assert_called_once_with()

    def test_loading_an_earlier_snapshot_restarts_the_live_move_sequence(self):
        event = _move_event(initial_position())
        self.feedback.start_move(replace(event, sequence=5), 100)
        self.feedback.start_move(event, 200)
        self.place.play.assert_called_once_with()
        self.feedback.clear(reset_move=True)
        self.feedback.start_move(event, 300)
        self.assertEqual(self.place.play.call_count, 2)
