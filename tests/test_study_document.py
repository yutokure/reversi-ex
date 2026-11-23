from dataclasses import replace
import unittest

from reversi_ex.ai.profiles import DifficultyId, EngineId, resolve_profile
from reversi_ex.application.configuration import AiSeatConfig, AnalysisConfig
from reversi_ex.application.match import MatchSession
from reversi_ex.domain import Cell, IllegalMove, initial_position, legal_moves
from reversi_ex.storage.legacy_board import parse_legacy_board
from reversi_ex.study import StudyDocument


class StudyDocumentTest(unittest.TestCase):
    def test_snapshot_keeps_all_rule_boards_and_source_display_unchanged(self):
        session = MatchSession("source", initial_position())
        session.submit_move((3, 2))
        before = AiSeatConfig.choose("ex", "normal")
        after = AiSeatConfig.choose("egaroucid", "easy")
        session.record_ai_change(Cell.WHITE, before, after, 1)
        session.submit_move(legal_moves(session.latest.position)[0].coordinate)
        source_cursor = session.show_sequence(2)
        history = session.history

        study = StudyDocument.from_match(session)

        self.assertEqual(study.source_match_id, session.match_id)
        self.assertEqual(study.initial_position, history[0].position)
        self.assertEqual([node.position for node in study.mainline], [history[i].position for i in (0, 1, 3)])
        self.assertEqual(study.selected_node.position, source_cursor.position)
        study.select_node(0)
        study.preview_move((2, 3))
        study.create_branch()
        self.assertEqual(session.history, history)
        self.assertIs(session.displayed, source_cursor)
        session.show_latest()
        session.submit_move(legal_moves(session.latest.position)[0].coordinate)
        self.assertEqual(len(study.mainline), 3)

    def test_preview_is_temporary_and_explicit_branches_survive_mainline_return(self):
        session = MatchSession("source", initial_position())
        session.submit_move((3, 2))
        study = StudyDocument.from_match(session)
        root = study.select_node(0)
        mainline = study.mainline

        preview = study.preview_move((2, 3))
        self.assertEqual(study.nodes, mainline)
        self.assertEqual(study.selected_node, root)
        self.assertEqual(study.displayed_position, preview)
        study.clear_preview()
        self.assertEqual(study.displayed_position, root.position)
        with self.assertRaises(ValueError):
            study.create_branch()

        study.preview_move((2, 3))
        branch = study.create_branch()
        study.set_annotation("別案")
        study.preview_move(legal_moves(branch.position)[0].coordinate)
        child = study.create_branch()
        self.assertEqual(child.parent_id, branch.node_id)
        self.assertEqual(study.return_to_mainline(), root)
        self.assertEqual(study.mainline, mainline)
        self.assertEqual(study.select_node(branch.node_id).annotation, "別案")
        self.assertEqual(study.select_node(child.node_id), child)

    def test_untrusted_or_stale_previews_cannot_create_another_move(self):
        session = MatchSession("source", initial_position())
        session.submit_move((3, 2))
        study = StudyDocument.from_match(session)
        study.select_node(0)
        study.preview_move((2, 3))
        study.select_node(1)
        study.select_node(0)
        with self.assertRaises(ValueError):
            study.create_branch()

        study.preview_move((2, 3))
        with self.assertRaises(IllegalMove):
            study.preview_move((0, 0))
        self.assertIsNone(study.preview_position)
        with self.assertRaises(ValueError):
            study.create_branch()
        with self.assertRaises(ValueError):
            study.select_node(False)
        self.assertEqual(study.nodes, study.mainline)

    def test_history_follows_the_chosen_path_across_interleaved_branch_ids(self):
        study = StudyDocument.from_moves(initial_position(), ((5, 4), (3, 5)))
        root = study.select_node(0)
        study.preview_move((3, 2))
        branch = study.create_branch()
        study.select_node(0)
        study.preview_move((2, 3))
        sibling = study.create_branch()

        study.select_node(branch.node_id)
        first, second, *_ = legal_moves(branch.position)
        study.preview_move(first.coordinate)
        child = study.create_branch()
        study.select_node(branch.node_id)
        self.assertEqual(study.navigate_history("next"), child)
        self.assertEqual(study.navigate_history("previous"), branch)
        study.preview_move(second.coordinate)
        alternate = study.create_branch()

        self.assertEqual(study.history_bounds, (2, 2))
        self.assertEqual(study.navigate_history("previous"), branch)
        self.assertEqual(study.navigate_history("first"), root)
        self.assertEqual(study.navigate_history("next"), branch)
        self.assertEqual(study.navigate_history("latest"), alternate)
        self.assertEqual(study.navigate_history("next"), alternate)
        study.select_node(branch.node_id)
        self.assertEqual(study.history_bounds, (1, 1))
        self.assertEqual(study.navigate_history("next"), branch)
        study.select_node(sibling.node_id)
        self.assertEqual(study.navigate_history("previous"), root)
        self.assertEqual(study.navigate_history("next"), sibling)
        self.assertEqual(study.return_to_mainline(), root)
        self.assertEqual(study.navigate_history("latest"), study.mainline[-1])

    def test_pv_branch_only_persists_the_explicitly_displayed_prefix(self):
        study = StudyDocument(initial_position())
        line = ((5, 4), (3, 5), (2, 6))
        first = study.preview_line(line)
        self.assertTrue(study.advance_preview())
        second = study.displayed_position
        self.assertNotEqual(first, second)
        self.assertEqual(study.displayed_node, study.preview_node)
        self.assertEqual(study.displayed_last_move, line[1])
        self.assertEqual(study.origin().preview_move, line[0])
        self.assertEqual(len(study.nodes), 1)
        branch = study.create_branch()
        self.assertEqual(len(study.nodes), 3)
        self.assertEqual(tuple(node.move for node in study.nodes[1:]), line[:2])
        self.assertEqual(branch.position, second)
        self.assertIsNone(study.preview_position)

    def test_branch_normalizes_forced_pass_and_preserves_terminal_source(self):
        session = MatchSession("forced", initial_position(width=4, height=4))
        for square in ((2, 3), (3, 3), (3, 2), (1, 3), (0, 3), (3, 1), (3, 0)):
            session.submit_move(square)
        study = StudyDocument.from_match(session)
        self.assertIs(study.preview_move((0, 1)).side_to_move, Cell.WHITE)
        branch = study.create_branch()
        self.assertIs(branch.passed, Cell.BLACK)
        study.preview_move((1, 0))
        terminal = study.create_branch()
        self.assertIs(terminal.result.winner, Cell.WHITE)
        with self.assertRaises(ValueError):
            study.preview_move((0, 0))
        self.assertIsNone(session.latest.result)

    def test_initial_pass_and_explicit_profile_are_independent(self):
        position = parse_legacy_board(".WB#\n####\n####\n####", side_to_move=Cell.WHITE)
        session = MatchSession("opening", position)
        explicit = AnalysisConfig.choose("egaroucid", "easy", scoring_id="egaroucid_discs")
        study = StudyDocument.from_match(session, analysis_config=explicit)
        self.assertEqual(study.analysis_config, explicit)
        self.assertIs(study.mainline[0].position.side_to_move, Cell.WHITE)
        self.assertIs(study.mainline[1].passed, Cell.WHITE)
        self.assertIs(study.selected_node.position.side_to_move, Cell.BLACK)
        study.select_node(0)
        study.preview_move((0, 0))
        profile = resolve_profile("ex", "hard")
        study.set_analysis_profile(profile)
        self.assertIsNone(study.preview_position)
        self.assertEqual(study.analysis_config, replace(explicit, profile=profile))
        self.assertEqual(study.analysis_revision, 1)
        study.set_analysis_profile(profile)
        self.assertEqual(study.analysis_revision, 1)

    def test_fresh_study_defaults_depend_on_board(self):
        standard = StudyDocument(initial_position())
        self.assertIs(standard.analysis_profile.engine_id, EngineId.EGAROUCID)
        self.assertIs(standard.analysis_profile.difficulty_id, DifficultyId.MASTER)
        self.assertTrue(standard.analysis_config.visible)
        extended = StudyDocument(initial_position(width=8, height=10))
        self.assertEqual(extended.analysis_profile, resolve_profile("ex", "master"))
        sparse_rows = "BW......\n" + "\n".join(["........"] * 7)
        sparse = StudyDocument(parse_legacy_board(sparse_rows))
        self.assertEqual(sparse.analysis_profile, resolve_profile("ex", "master"))
