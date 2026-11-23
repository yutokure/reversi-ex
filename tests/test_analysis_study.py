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
        self.stopped = []
        self.replies = {}
        self.verified_asset = None
        self.native_status = None
        self.native_preparations = []
        self.defer_stop = False

    def submit(self, request):
        self.submitted.append(request)
        return True

    def cancel(self, request):
        self.cancelled.append(request)

    def stop_analysis(self, request):
        self.stopped.append(request)
        if not self.defer_stop:
            self.replies.setdefault(request.job_id, SearchReply(request, "cancelled"))

    def native_asset_id(self, profile):
        return self.verified_asset

    def prepare_native(self, position, profile, *, retry=False):
        self.native_preparations.append((position, profile))
        return self.native_status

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
        self.assertIsNone(self.analysis.current_reply)
        self.assertEqual(self.analysis.selected_evaluation().node_id, current.node_id)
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

    def test_explicit_stop_keeps_same_job_checkpoint_but_navigation_invalidates_pending_stop(self):
        for engine in ("ex", "egaroucid"):
            with self.subTest(engine=engine):
                self.study.select_node(2)
                self.study.set_analysis_config(AnalysisConfig.choose(engine, "easy", visible=True))
                runtime = RecordedRuntime()
                runtime.defer_stop = True
                if engine == "egaroucid":
                    runtime.verified_asset = "active-assets"
                analysis = StudyAnalysis(self.study, runtime)

                def partial(request):
                    result = replace(result_for(request.position), status="partial")
                    if engine == "egaroucid":
                        result = replace(result, value_kind="egaroucid_disc_difference",
                                         scoring_id="egaroucid_discs", asset_id=runtime.verified_asset)
                    runtime.replies[request.job_id] = SearchReply(request, result.status, result)

                analysis.start_current()
                current = runtime.submitted[-1]
                analysis.stop_current()
                self.assertTrue(analysis.current_pending)
                partial(current)
                analysis.update()
                self.assertFalse(analysis.current_pending)
                self.assertEqual(analysis.current_reply.result.status, "partial")

                analysis.start_full()
                root = runtime.submitted[-1]
                analysis.stop_full()
                partial(root)
                analysis.update()
                self.assertFalse(analysis.full_pending)
                self.assertEqual(analysis.progress, (2, 3))
                self.assertEqual({entry.node_id for entry in analysis.evaluations}, {0, 2})
                analysis.start_full()
                to_discard = runtime.submitted[-1]
                self.assertEqual(to_discard.node_id, 1)
                analysis.stop_full()
                self.study.select_node(0)
                partial(to_discard)
                analysis.update()
                self.assertIn(to_discard, runtime.cancelled)
                self.assertEqual({entry.node_id for entry in analysis.evaluations}, {0, 2})
                self.assertEqual(runtime.stopped, [current, root, to_discard])

    def test_native_history_requires_the_verified_asset_for_current_and_full_reuse(self):
        config = AnalysisConfig.choose("egaroucid", "easy", visible=True, scoring_id="egaroucid_discs")
        self.study.set_analysis_config(config)
        entries = []
        for node, asset_id in zip(self.study.mainline, ("active-assets", "active-assets", "old-assets")):
            result = replace(result_for(node.position), asset_id=asset_id,
                             scoring_id="egaroucid_discs", value_kind="egaroucid_disc_difference")
            entries.append(NodeEvaluation(node.node_id, node.position.position_hash, config.profile,
                                          config.scoring_id, RULES_ID, asset_id, result))
        match, missing_proof, other_asset = entries
        missing_proof = replace(missing_proof, result=replace(missing_proof.result, asset_id=None))
        same_node_other_asset = replace(match, asset_id=other_asset.asset_id,
                                        result=replace(match.result, asset_id=other_asset.asset_id))
        entries = (match, missing_proof, other_asset, same_node_other_asset)

        for trusted_id in (None, "active-assets"):
            with self.subTest(trusted_id=trusted_id):
                runtime = RecordedRuntime()
                runtime.verified_asset = trusted_id
                analysis = StudyAnalysis(self.study, runtime)
                analysis.restore(entries)
                self.study.select_node(0)
                self.assertEqual(analysis.selected_evaluation(), match if trusted_id else None)
                for node_id in (1, 2):
                    self.study.select_node(node_id)
                    self.assertIsNone(analysis.selected_evaluation())
                self.assertEqual(analysis.evaluations, entries)
                self.assertEqual(len(evaluation_series(self.study, analysis.evaluations)), 3)

                analysis.start_full()
                self.assertEqual(analysis.progress, (1 if trusted_id else 0, 3))
                self.assertEqual(runtime.submitted[-1].node_id, 1 if trusted_id else 0)
                analysis.start_full(recompute=True)
                self.assertEqual(analysis.progress, (0, 3))
                self.assertEqual(runtime.submitted[-1].node_id, 0)
                self.assertEqual(analysis.evaluations, entries)

    def test_full_resume_waits_for_verified_current_assets_and_rejects_changed_metadata(self):
        config = AnalysisConfig.choose("egaroucid", "easy", visible=True)
        self.study.set_analysis_config(config)
        root = self.study.mainline[0]
        result = replace(result_for(root.position), value_kind="egaroucid_disc_difference",
                         scoring_id="egaroucid_discs", asset_id="active-assets")
        entry = NodeEvaluation(root.node_id, root.position.position_hash, config.profile, None,
                               RULES_ID, "active-assets", result)
        old_profile, old_asset = self.study.mainline[1:]
        retained = (entry, replace(entry, node_id=old_profile.node_id, position_hash=old_profile.position.position_hash,
                                   profile=replace(config.profile, engine_version="old-version"),
                                   result=replace(result, perspective=old_profile.position.side_to_move)),
                    replace(entry, node_id=old_asset.node_id, position_hash=old_asset.position.position_hash,
                            asset_id="old-assets", result=replace(result, asset_id="old-assets")))
        for verified_asset, first, finished in (("active-assets", 1, 1), ("changed-assets", 0, 0)):
            with self.subTest(verified_asset=verified_asset):
                runtime = RecordedRuntime()
                runtime.native_status = "native_preparing"
                analysis = StudyAnalysis(self.study, runtime)
                analysis.restore(retained)
                analysis.start_full()
                self.assertTrue(analysis.full_pending)
                self.assertEqual(runtime.submitted, [])
                self.assertEqual(runtime.native_preparations, [(root.position, config.profile)])
                runtime.verified_asset = verified_asset
                runtime.native_status = None
                analysis.update()
                self.assertEqual(analysis.progress, (finished, 3))
                self.assertEqual(runtime.submitted[-1].node_id, first)

    def test_native_readiness_gates_current_and_full_and_keeps_exact_failure_status(self):
        config = AnalysisConfig.choose("egaroucid", "easy", visible=True)
        self.study.set_analysis_config(config)
        self.runtime.native_status = "native_preparing"
        self.analysis.start_current()
        self.assertTrue(self.analysis.current_preparing)
        self.assertEqual(self.runtime.submitted, [])
        self.runtime.native_status = "eval_initialization_failed"
        self.analysis.update()
        self.assertFalse(self.analysis.current_pending)
        self.assertEqual(self.analysis.current_reply.status, "eval_initialization_failed")
        self.assertEqual(self.study.analysis_config, config)
        self.assertEqual(self.runtime.submitted, [])

        self.runtime.native_status = "native_preparing"
        self.analysis.start_full()
        self.assertTrue(self.analysis.full_pending)
        self.assertEqual(self.runtime.submitted, [])
        self.runtime.native_status = None
        self.analysis.update()
        first, = self.runtime.submitted
        self.assertEqual((first.kind, first.profile), (SearchKind.FULL_ANALYSIS, config.profile))

    def test_native_checkpoint_from_replaced_assets_is_ignored_after_explicit_stop(self):
        self.study.set_analysis_config(AnalysisConfig.choose("egaroucid", "easy", visible=True))
        self.runtime.verified_asset = "original-assets"
        self.runtime.defer_stop = True
        self.analysis.start_current()
        request, = self.runtime.submitted
        self.analysis.stop_current()
        result = replace(result_for(request.position), value_kind="egaroucid_disc_difference",
                         scoring_id="egaroucid_discs", asset_id="original-assets", status="partial")
        self.runtime.verified_asset = None
        self.runtime.replies[request.job_id] = SearchReply(request, result.status, result)
        self.analysis.update()
        self.assertEqual(self.analysis.current_reply.status, "failed")
        self.assertEqual(self.analysis.evaluations, ())

    def test_cache_rejects_other_effective_settings_and_explicit_reanalysis_keeps_history(self):
        node = self.study.mainline[0]
        self.study.select_node(node.node_id)
        result = result_for(node.position)
        entry = NodeEvaluation(node.node_id, node.position.position_hash, self.profile, None, RULES_ID, "builtin", result)
        incompatible = (
            replace(entry, profile=replace(self.profile, budget_ms=321)),
            replace(entry, profile=replace(self.profile, engine_version="ex-v1")),
            replace(entry, requested_scoring_id=result.scoring_id),
            replace(entry, rules_id="old-rules"),
            replace(entry, asset_id="other-assets"),
        )
        self.analysis.restore(incompatible)
        self.assertIsNone(self.analysis.selected_evaluation())
        self.analysis.start_full()
        self.assertEqual(self.analysis.progress, (0, 3))
        self.analysis.stop_full()

        self.analysis.restore((entry,))
        self.assertEqual(self.analysis.selected_evaluation(), entry)
        self.assertTrue(self.analysis.start_current())
        self.assertEqual(self.runtime.submitted[-1].kind, SearchKind.ANALYSIS)
        self.assertEqual(self.analysis.evaluations, (*incompatible, entry))

    def test_native_result_without_asset_id_stays_unverified_even_with_an_expected_id(self):
        config = AnalysisConfig.choose("egaroucid", "easy", visible=True)
        self.study.set_analysis_config(config)
        self.runtime.verified_asset = "active-assets"
        analysis = StudyAnalysis(self.study, self.runtime)
        analysis.start_current()
        request = self.runtime.submitted[-1]
        result = replace(result_for(request.position), scoring_id="egaroucid_discs",
                         value_kind="egaroucid_disc_difference")
        self.runtime.replies[request.job_id] = SearchReply(request, "complete", result)
        analysis.update()
        self.assertEqual(analysis.current_reply.result, result)
        self.assertNotEqual(analysis.evaluations[0].asset_id, "active-assets")
        self.assertIsNone(analysis.selected_evaluation())
        analysis.start_full()
        self.assertEqual(analysis.progress, (0, 3))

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
