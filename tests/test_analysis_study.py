from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from reversi_ex.ai.profiles import resolve_profile
from reversi_ex.ai.result import Candidate, EngineResult
from reversi_ex.ai.runtime import RULES_ID, SearchKind, SearchReply
from reversi_ex.analysis import StudyAnalysis
from reversi_ex.analysis.export import export_analysis_csv
from reversi_ex.analysis.series import evaluation_series, improvements, legal_candidates
from reversi_ex.analysis.study_analysis import NodeEvaluation
from reversi_ex.application.configuration import AnalysisConfig
from reversi_ex.domain import Cell, legal_moves, resolve_turn
from reversi_ex.storage.legacy_board import parse_legacy_board
from reversi_ex.study import StudyDocument
from reversi_ex.study.standard import parse_standard_transcript


class RecordedRuntime:
    def __init__(self):
        self.submitted = []
        self.cancelled = []
        self.replies = {}

    def submit(self, request):
        self.submitted.append(request)
        return True

    def cancel(self, request):
        self.cancelled.append(request)

    def poll(self, request):
        return self.replies.pop(request.job_id, None)

    def complete(self, request, *, status="complete"):
        self.replies[request.job_id] = SearchReply(
            request, status, result_for(request.position) if status == "complete" else None,
        )


def result_for(position):
    turn = resolve_turn(position)
    candidates = tuple(
        Candidate(move.coordinate, value, (move.coordinate,))
        for value, move in zip((10, 7, 5, 1), legal_moves(turn.position))
    )
    return EngineResult(
        candidates, "ex_points", position.side_to_move, "ex_pt_v1_most",
        "search", "complete", 1, score=10, passed=turn.passed, bound="exact", completeness="estimated",
    )


class StudyAnalysisTest(unittest.TestCase):
    def setUp(self):
        self.study = parse_standard_transcript("f5d6")
        self.profile = resolve_profile("ex", "very_easy")
        self.study.set_analysis_config(AnalysisConfig(self.profile, visible=True))
        self.runtime = RecordedRuntime()
        self.analysis = StudyAnalysis(self.study, self.runtime)

    def test_current_preempts_full_with_progress_and_stops_without_losing_results(self):
        self.analysis.start_full()
        full_root = self.runtime.submitted[-1]
        self.assertEqual(full_root.kind, SearchKind.FULL_ANALYSIS)
        self.analysis.start_current()
        current = self.runtime.submitted[-1]
        self.assertEqual(current.kind, SearchKind.ANALYSIS)
        self.runtime.complete(full_root, status="preempted")
        self.analysis.update()
        self.assertEqual(self.analysis.progress, (0, 3))
        self.assertEqual(self.runtime.submitted, [full_root, current])
        self.runtime.complete(current)
        self.analysis.update()
        retried = self.runtime.submitted[-1]
        self.assertEqual(retried.node_id, full_root.node_id)
        self.assertNotEqual(retried.job_id, full_root.job_id)
        self.runtime.complete(retried)
        self.analysis.update()
        active = self.runtime.submitted[-1]
        self.assertEqual(self.analysis.progress, (1, 3))
        self.analysis.stop()
        self.runtime.complete(active)
        self.analysis.update()
        self.assertEqual({entry.node_id for entry in self.analysis.evaluations}, {0, 2})
        self.assertEqual(self.analysis.current_reply.request, current)
        self.analysis.start_full()
        self.assertEqual(self.analysis.progress, (2, 3))
        self.assertEqual(self.runtime.submitted[-1].node_id, 1)

    def test_same_position_and_profile_round_trips_discard_stale_replies(self):
        self.analysis.start_current()
        first = self.runtime.submitted[-1]
        self.study.select_node(0)
        self.study.select_node(first.node_id)
        self.runtime.complete(first)
        self.analysis.update()
        self.assertIn(first, self.runtime.cancelled)
        self.assertIsNone(self.analysis.current_reply)
        self.analysis.start_full()
        full = self.runtime.submitted[-1]
        self.analysis.start_current()
        current = self.runtime.submitted[-1]
        self.study.set_analysis_profile(resolve_profile("ex", "easy"))
        self.study.set_analysis_profile(self.profile)
        self.runtime.complete(current)
        self.runtime.complete(full)
        self.analysis.update()
        self.assertCountEqual(self.runtime.cancelled, (first, full, current))
        self.assertFalse(self.analysis.full_pending)
        self.assertFalse(self.analysis.evaluations)
        self.assertIsNone(self.analysis.current_reply)

    def test_black_white_graph_series_and_same_node_improvement(self):
        entries = tuple(
            NodeEvaluation(node.node_id, node.position.position_hash, self.profile, None, RULES_ID,
                           "builtin", result_for(node.position))
            for node in self.study.mainline
        )
        variant = replace(entries[1], profile=resolve_profile("ex", "easy"))
        upper = replace(entries[2], result=replace(entries[2].result, bound="upper"))
        black = evaluation_series(self.study, (*entries[:2], variant, upper))
        white = evaluation_series(self.study, (*entries[:2], variant, upper), view=Cell.WHITE)
        self.assertEqual([[point.value for point in group.points] for group in black], [[10, -10], [-10]])
        self.assertEqual([[point.value for point in group.points] for group in white], [[-10, 10], [10]])
        self.assertEqual({item.unit for item in black}, {"pt"})
        suggestions = improvements(self.study, entries)
        self.assertTrue(suggestions)
        self.assertTrue(all(item.unit == "pt" and not item.exact for item in suggestions))
        self.assertEqual(improvements(self.study, (replace(entries[0], result=replace(
            entries[0].result, candidates=entries[0].result.candidates[:1],
        )),)), ())
        with TemporaryDirectory() as directory:
            path = Path(directory) / "analysis.csv"
            export_analysis_csv(path, self.study, entries, view=Cell.WHITE)
            content = path.read_text(encoding="utf-8-sig")
            self.assertIn("value_kind,unit,perspective", content)
            self.assertIn("ex_points,pt,white,search", content)
            self.assertIn("d3,-10,d3,search", content)

    def test_forced_pass_and_illegal_continuation_are_replayed(self):
        position = parse_legacy_board(".WB#\n####\n####\n####", side_to_move=Cell.WHITE)
        result = result_for(position)
        self.assertIs(result.passed, Cell.WHITE)
        self.assertEqual(legal_candidates(position, result)[0].pv, ((0, 0),))
        illegal = Candidate((0, 0), -2, ((0, 0), (1, 0)))
        cleaned = legal_candidates(position, replace(result, candidates=(illegal, Candidate((3, 3), 0))))
        self.assertEqual(cleaned, (replace(illegal, pv=()),))
