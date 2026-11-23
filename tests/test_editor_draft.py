import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from reversi_ex.application.match import MatchSession, MatchStateError, TurnPassed
from reversi_ex.domain import Cell, Mode, Victory, initial_position, legal_moves
from reversi_ex.editor import BoardDraft, GenerationSource, PaintMode
from reversi_ex.storage.board_records import BoardLibrary, board_from_dict, board_to_dict
from reversi_ex.storage.legacy_board import parse_legacy_board, serialize_legacy_board


def paint(draft, start, end, cell, mode=PaintMode.BRUSH, **options):
    draft.begin_stroke(start, cell, mode, **options)
    draft.extend_stroke(end)
    draft.finish_stroke()


class DraftTests(unittest.TestCase):
    def test_fast_drag_is_one_action_and_leaving_the_board_breaks_interpolation(self):
        draft = BoardDraft()
        base = draft.position
        draft.begin_stroke((0, 0), Cell.BLACK, mirror_y=True)
        draft.extend_stroke((7, 0))
        draft.extend_stroke(None)
        draft.extend_stroke((7, 2))
        self.assertEqual(draft.cell_at((3, 0)), Cell.BLACK)
        self.assertEqual(draft.cell_at((3, 7)), Cell.BLACK)
        self.assertEqual(draft.cell_at((7, 1)), Cell.EMPTY)
        self.assertIs(draft.position, base)
        self.assertTrue(draft.finish_stroke())
        painted = draft.position
        self.assertTrue(draft.undo())
        self.assertIs(draft.position, base)
        self.assertFalse(draft.can_undo)
        draft.begin_stroke((0, 0), Cell.WALL)
        draft.cancel_stroke()
        self.assertTrue(draft.can_redo)
        self.assertTrue(draft.redo())
        self.assertIs(draft.position, painted)
        self.assertTrue(draft.undo())
        paint(draft, (0, 0), (0, 0), Cell.EMPTY)
        self.assertTrue(draft.can_redo)
        paint(draft, (0, 0), (0, 0), Cell.WHITE)
        self.assertFalse(draft.can_redo)

    def test_shape_preview_region_fill_and_both_reflections(self):
        draft = BoardDraft()
        draft.begin_stroke((1, 1), Cell.WALL, PaintMode.LINE)
        draft.extend_stroke((6, 1))
        self.assertEqual(draft.cell_at((3, 1)), Cell.WALL)
        draft.extend_stroke((1, 6))
        self.assertEqual(draft.cell_at((3, 1)), Cell.EMPTY)
        draft.finish_stroke()
        self.assertEqual(draft.position.cell_at((1, 3)), Cell.WALL)
        self.assertTrue(draft.undo())

        paint(draft, (1, 1), (6, 6), Cell.WALL, PaintMode.RECTANGLE)
        paint(draft, (2, 2), (0, 0), Cell.WHITE, PaintMode.FILL)
        self.assertEqual(draft.position.cell_at((5, 5)), Cell.WHITE)
        self.assertEqual(draft.position.cell_at((0, 0)), Cell.EMPTY)
        self.assertEqual(draft.position.cell_at((6, 3)), Cell.WALL)
        self.assertTrue(draft.undo())
        self.assertEqual(draft.position.cell_at((5, 5)), Cell.EMPTY)
        paint(draft, (1, 2), (1, 2), Cell.BLACK, mirror_x=True, mirror_y=True)
        for square in ((1, 2), (6, 2), (1, 5), (6, 5)):
            self.assertEqual(draft.position.cell_at(square), Cell.BLACK)

    def test_resize_keeps_top_left_and_stamp_respects_odd_rectangles(self):
        original = parse_legacy_board("B...#\n.....\n.....\nW....", victory=Victory.LEAST)
        draft = BoardDraft(original)
        with self.assertRaises(ValueError):
            draft.resize(65, 4)
        self.assertFalse(draft.can_undo)
        self.assertTrue(draft.resize(4, 7))
        self.assertEqual(serialize_legacy_board(draft.position), "B...\n....\n....\nW...\n....\n....\n....")
        self.assertTrue(draft.undo())
        self.assertIs(draft.position, original)
        self.assertTrue(draft.resize(63, 7))
        paint(draft, (30, 2), (30, 2), Cell.WALL)
        before_stamp = draft.position
        self.assertTrue(draft.stamp_opening())
        for square, color in (((30, 2), Cell.WHITE), ((31, 2), Cell.BLACK),
                              ((30, 3), Cell.BLACK), ((31, 3), Cell.WHITE)):
            self.assertEqual(draft.position.cell_at(square), color)
        self.assertEqual(draft.position.cell_at((4, 0)), Cell.WALL)
        self.assertEqual(draft.position.victory, Victory.LEAST)
        self.assertTrue(draft.undo())
        self.assertIs(draft.position, before_stamp)

    def test_trial_preserves_undo_redo_and_displayed_edit_uses_past_position(self):
        draft = BoardDraft(initial_position(), player_color=Cell.WHITE)
        paint(draft, (0, 0), (0, 0), Cell.WALL)
        paint(draft, (7, 7), (7, 7), Cell.BLACK)
        self.assertTrue(draft.undo())
        unsaved = draft.state
        start = draft.begin_trial()
        self.assertEqual((start.player_color, start.starting_color), (Cell.WHITE, Cell.WHITE))
        game = MatchSession.start_trial("trial", start.position, player_color=start.player_color,
                                        starting_color=start.starting_color)
        for _ in range(2):
            game.submit_move(legal_moves(game.latest.position)[0].coordinate)
        history = game.history
        draft.return_to_draft()
        self.assertIs(draft.state, unsaved)
        self.assertTrue(draft.can_redo)
        self.assertTrue(draft.dirty)

        draft.begin_trial()
        with self.assertRaises(MatchStateError):
            draft.resize(4, 4)
        past = game.show_sequence(1)
        self.assertTrue(draft.edit_displayed(past.position))
        self.assertEqual(draft.position, past.position)
        self.assertEqual(draft.state.starting_color, past.position.side_to_move)
        self.assertFalse(draft.can_redo)
        self.assertTrue(draft.undo())
        self.assertIs(draft.state, unsaved)
        self.assertTrue(draft.redo())
        self.assertEqual(draft.position, past.position)
        self.assertEqual(game.history, history)

    def test_terminal_draft_stays_editable_and_opening_pass_is_a_match_event(self):
        draft = BoardDraft()
        with self.assertRaises(MatchStateError):
            draft.begin_trial()
        self.assertFalse(draft.in_trial)
        self.assertEqual(serialize_legacy_board(draft.position), "\n".join(["........"] * 8))
        draft.import_position(parse_legacy_board(".WB#\n####\n####\n####"))
        draft.set_starting_color(Cell.WHITE)
        start = draft.begin_trial()
        self.assertEqual((start.player_color, start.starting_color), (Cell.BLACK, Cell.WHITE))
        game = MatchSession.start_trial("trial", start.position, player_color=start.player_color,
                                        starting_color=start.starting_color)
        self.assertEqual(game.events, (TurnPassed("trial", 1, Cell.WHITE),))
        self.assertIs(game.latest.position.side_to_move, Cell.BLACK)
        draft.return_to_draft()
        self.assertIs(draft.state.starting_color, Cell.WHITE)

    def test_displayed_trial_keeps_its_template_source_and_new_template_uses_its_own(self):
        source = GenerationSource("cave", "pinned-version", 1337)
        draft = BoardDraft(initial_position(), generation=source)
        trial = draft.begin_trial()
        draft.edit_displayed(trial.position.with_turn(Cell.WHITE))
        self.assertEqual(draft.state.generation, source)
        unrelated = initial_position(Mode.NORMAL, 5, 6)
        draft.edit_displayed(unrelated)
        self.assertIsNone(draft.state.generation)
        self.assertTrue(draft.undo())
        self.assertEqual(draft.state.generation, source)
        other_source = GenerationSource("rooms", "pinned-version", 22)
        draft.edit_displayed(unrelated, generation=other_source)
        self.assertEqual(draft.state.generation, other_source)


class BoardLibraryTests(unittest.TestCase):
    def test_round_trip_versioned_records_and_reject_invalid_records(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        source = GenerationSource("cave", "pinned-version", 1337)
        draft = BoardDraft(initial_position(), player_color=Cell.WHITE, starting_color=Cell.BLACK, generation=source)
        draft.set_victory(Victory.LEAST)
        library = BoardLibrary(directory)
        saved = library.save(" 洞窟盤面 ", draft.state)
        path = directory / f"{saved.record_id}.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(BoardLibrary(directory).load(saved.record_id), saved)
        self.assertEqual(saved.name, "洞窟盤面")
        for invalid in ({"schema_version": True}, {"schema_version": 2}, {"player_color": 1},
                        {"board": "BW#?"}, {"generation": {"id": "cave", "version": "1", "seed": False}}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                board_from_dict({**board_to_dict(saved), **invalid})
        (directory / "wrong.json").write_text("{}", encoding="utf-8")
        listing = library.listing()
        self.assertEqual(listing.records, (saved,))
        self.assertEqual(listing.unreadable, ("wrong.json",))
        with self.assertRaises(ValueError):
            library.delete("../not-a-record")

    def test_failure_keeps_prior_record_and_named_boards_can_be_deleted_independently(self):
        library = BoardLibrary(self.enterContext(TemporaryDirectory()))
        draft = BoardDraft()
        original = library.save("original", draft.state)
        copy = library.save("copy", draft.state)
        draft.stamp_opening()
        with patch("reversi_ex.storage.json_files.os.replace", side_effect=OSError("write failed")):
            with self.assertRaises(OSError):
                library.save("original", draft.state, record_id=original.record_id)
        self.assertEqual(library.load(original.record_id), original)
        self.assertTrue(draft.dirty)
        self.assertEqual(tuple(library.directory.glob("*.tmp")), ())
        library.delete(copy.record_id)
        self.assertEqual(library.listing().records, (original,))
