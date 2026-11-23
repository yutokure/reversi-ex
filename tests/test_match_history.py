from dataclasses import replace
import unittest

from reversi_ex.application import MatchEnded, MatchSession, MatchStateError, MoveApplied, TurnPassed, replay_history
from reversi_ex.domain import Cell, DiscCounts, IllegalMove, MatchResult, Mode, Victory, initial_position, legal_moves
from reversi_ex.storage.legacy_board import parse_legacy_board, serialize_legacy_board


class MatchHistoryTest(unittest.TestCase):
    def test_normal_black_trial_player_color_and_explicit_trial_override(self):
        normal = MatchSession("normal", initial_position())
        self.assertIs(normal.latest.position.side_to_move, Cell.BLACK)
        self.assertEqual(normal.events, ())
        draft = parse_legacy_board(serialize_legacy_board(normal.initial_position))
        trial = MatchSession.start_trial("trial", draft, player_color=Cell.WHITE)
        self.assertIs(trial.latest.position.side_to_move, Cell.WHITE)
        self.assertEqual(trial.events, ())
        self.assertIs(draft.side_to_move, Cell.BLACK)
        self.assertEqual(draft.stones, trial.initial_position.stones)
        explicit = MatchSession.start_trial(
            "explicit", draft, player_color=Cell.WHITE, starting_color=Cell.BLACK
        )
        self.assertIs(explicit.initial_position, draft)

    def test_trial_start_commits_forced_pass_or_rejects_terminal_draft(self):
        draft = parse_legacy_board(".WB#\n####\n####\n####")
        trial = MatchSession.start_trial("trial", draft, player_color=Cell.WHITE)
        self.assertEqual(trial.events, (TurnPassed("trial", 1, Cell.WHITE),))
        self.assertIs(trial.initial_position.side_to_move, Cell.WHITE)
        self.assertIs(trial.latest.position.side_to_move, Cell.BLACK)
        self.assertEqual(trial.show_first().position.stones, trial.latest.position.stones)
        self.assertEqual(replay_history("trial", trial.initial_position, trial.events), trial.history)
        with self.assertRaises(ValueError):
            replay_history("trial", trial.initial_position, ())

        terminal = parse_legacy_board("B...\n....\n....\n....")
        with self.assertRaises(MatchStateError):
            MatchSession.start_trial("terminal", terminal, player_color=Cell.WHITE)
        with self.assertRaises(MatchStateError):
            MatchSession("terminal", terminal)
        self.assertEqual(serialize_legacy_board(terminal), "B...\n....\n....\n....")

    def test_review_navigation_does_not_replace_or_resume_from_past(self):
        session = MatchSession("normal", initial_position())
        for _ in range(2):
            session.submit_move(legal_moves(session.latest.position)[0].coordinate)
        latest, events = session.latest, session.events
        self.assertEqual(session.show_first().sequence, 0)
        self.assertEqual(session.show_previous().sequence, 0)
        self.assertEqual(session.show_next().sequence, 1)
        self.assertEqual(session.show_previous().sequence, 0)
        with self.assertRaises(MatchStateError):
            session.submit_move(legal_moves(session.displayed.position)[0].coordinate)
        self.assertIs(session.latest, latest)
        self.assertEqual(session.events, events)
        self.assertIs(session.show_latest(), latest)
        self.assertIs(session.show_next(), latest)
        with self.assertRaises(IllegalMove):
            session.submit_move((-1, 0))
        self.assertIs(session.latest, latest)
        self.assertEqual(session.events, events)
        self.assertEqual(session.submit_move(legal_moves(latest.position)[0].coordinate)[0].sequence, 3)

    def test_reachable_four_by_four_commits_move_pass_and_early_end(self):
        start = initial_position(Mode.NORMAL, 4, 4)
        session = MatchSession("small", start)
        for square in ((2, 3), (3, 3), (3, 2), (1, 3), (0, 3), (3, 1), (3, 0)):
            self.assertEqual(len(session.submit_move(square)), 1)
        self.assertEqual(
            [move.coordinate for move in legal_moves(session.latest.position)],
            [(1, 0), (2, 0), (0, 1), (0, 2)],
        )
        move, passed = session.submit_move((0, 1))
        self.assertIsInstance(move, MoveApplied)
        self.assertEqual((move.match_id, move.sequence, move.color), ("small", 8, Cell.WHITE))
        self.assertEqual(passed, TurnPassed("small", 9, Cell.BLACK))
        self.assertIs(session.latest.last_move, move)
        self.assertIs(session.latest.position.side_to_move, Cell.WHITE)
        self.assertIs(session.show_previous().position.side_to_move, Cell.BLACK)
        self.assertEqual(session.show_latest().sequence, 9)

        move, ended = session.submit_move((1, 0))
        self.assertIsInstance(move, MoveApplied)
        self.assertEqual(move.sequence, 10)
        self.assertEqual(ended, MatchEnded("small", 11, MatchResult(DiscCounts(2, 11), Victory.MOST, Cell.WHITE)))
        self.assertIs(session.latest.last_move, move)
        self.assertEqual(serialize_legacy_board(session.latest.position), ".W.B\nWWWW\n.WWW\nBWWW")
        with self.assertRaises(MatchStateError):
            session.submit_move((0, 0))
        replayed = replay_history("small", start, iter(session.events))
        self.assertEqual(replayed, session.history)

        events = session.events
        for invalid in (
            events[:-1],
            events[:8] + events[9:],
            (replace(events[0], match_id="other"), *events[1:]),
            (replace(events[0], sequence=2), *events[1:]),
            (replace(events[0], move=replace(events[0].move, captures=())), *events[1:]),
            (*events[:-1], replace(ended, result=replace(ended.result, winner=Cell.BLACK))),
            (*events, events[0]),
        ):
            with self.assertRaises(ValueError):
                replay_history("small", start, invalid)
        self.assertEqual(session.events, events)
