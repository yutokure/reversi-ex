from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from reversi_ex.ai.native import NativeResult
from reversi_ex.ai.profiles import (
    EX_ENGINE_VERSION, EX_PYTHON_POLICY, EX_PYTHON_SEARCH_REVISION,
    ex_evaluation_asset, legacy_ex_profile, resolve_profile,
)
from reversi_ex.ai.result import Candidate, CandidateRange, EngineResult, ExCandidate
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

    def egaroucid_search(self):
        return "egaroucid-generic", "egaroucid-bridge-r1"

    def matches_ex_search(self, result):
        return (result.backend, result.search_policy, result.search_revision) == (
            "ex-native-generic-v2", "ex-v6-controller-1", "ex-core-r1",
        )

    def prepare_native(self, request, *, retry=False):
        self.native_preparations.append(request)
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
        Candidate(move.coordinate, 10 - index, (move.coordinate,))
        for index, move in enumerate(legal_moves(turn.position))
    )
    return EngineResult(
        candidates, "ex_points", position.side_to_move, "ex_pt_v1_most",
        "search", "complete", 1, score=10, passed=turn.passed, bound="exact", completeness="estimated",
        backend="ex-python", search_policy=EX_PYTHON_POLICY, search_revision=EX_PYTHON_SEARCH_REVISION,
    )


def native_result_for(position, profile, asset="active-assets"):
    result = result_for(position)
    return NativeResult(
        result.candidates, "egaroucid_disc_difference", result.perspective, "egaroucid_discs", "search", "complete",
        profile.level, score=result.score, bound="unreported", asset_id=asset, passed=result.passed,
        completeness=f"level_{profile.level}" if profile.level is not None else "time_iteration",
        search_mode=profile.search_mode, level=profile.level, book_accuracy=profile.book_accuracy,
        all_candidates=True, comparison_depth=profile.level, comparison_mpc_percent=100,
        backend="egaroucid-generic", search_policy=profile.search_mode, search_revision="egaroucid-bridge-r1",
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
                        result = native_result_for(request.position, request.profile, runtime.verified_asset)
                        result = replace(result, status="partial", all_candidates=False, candidates=result.candidates[:1])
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
                self.assertEqual(analysis.progress, (2 if engine == "ex" else 0, 3))
                self.assertEqual({entry.node_id for entry in analysis.evaluations}, {0, 2})
                analysis.start_full()
                to_discard = runtime.submitted[-1]
                self.assertEqual(to_discard.node_id, 1 if engine == "ex" else 0)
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
            result = native_result_for(node.position, config.profile, asset_id)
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
        result = native_result_for(root.position, config.profile)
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
                verifier, = runtime.native_preparations
                self.assertEqual((verifier.position, verifier.profile, verifier.kind),
                                 (root.position, config.profile, SearchKind.FULL_ANALYSIS))
                runtime.verified_asset = verified_asset
                runtime.native_status = None
                analysis.update()
                self.assertEqual(analysis.progress, (finished, 3))
                self.assertEqual(runtime.submitted[-1].node_id, first)
                self.assertEqual(runtime.native_preparations[1], verifier)
                self.assertIn(verifier, runtime.cancelled)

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
        preparing = self.runtime.native_preparations[-1]
        self.runtime.native_status = None
        self.analysis.update()
        first, = self.runtime.submitted
        self.assertEqual(first, preparing)
        self.assertEqual((first.kind, first.profile), (SearchKind.FULL_ANALYSIS, config.profile))

    def test_full_resume_distinguishes_v3_coverage_from_displayable_checkpoints(self):
        for difficulty, status, label, all_candidates, preliminary, expected in (
            ("very_hard", "partial", "level_18_presearch", True, True, 0),
            ("very_hard", "timeout", "level_18", False, False, 0),
            ("very_hard", "partial", "level_18", True, False, 1),
            ("master", "partial", "time_iteration", True, False, 0),
            ("master", "timeout", "time_iteration", True, False, 1),
            ("master", "partial", "exact", True, False, 1),
        ):
            with self.subTest(difficulty=difficulty, status=status, label=label, all_candidates=all_candidates):
                config = AnalysisConfig.choose("egaroucid", difficulty, visible=True)
                self.study.set_analysis_config(config)
                node = self.study.mainline[0]
                self.study.select_node(node.node_id)
                result = native_result_for(node.position, config.profile)
                result = replace(result, status=status, completeness=label, all_candidates=all_candidates,
                                 bound="exact" if label == "exact" else "unreported", preliminary=preliminary,
                                 candidates=result.candidates if all_candidates else result.candidates[:1])
                entry = NodeEvaluation(node.node_id, node.position.position_hash, config.profile, None,
                                       RULES_ID, result.asset_id, result)
                runtime = RecordedRuntime()
                runtime.verified_asset = result.asset_id
                analysis = StudyAnalysis(self.study, runtime)
                analysis.restore((entry,))
                self.assertEqual(analysis.selected_evaluation(), entry)
                analysis.start_full()
                self.assertEqual(analysis.progress, (expected, 3))
                self.assertEqual(runtime.submitted[0].node_id, expected)

    def test_native_tentative_current_checkpoint_preserves_previous_full_coverage(self):
        config = AnalysisConfig.choose("egaroucid", "easy", visible=True)
        self.study.set_analysis_config(config)
        self.runtime.verified_asset = "active-assets"
        node = self.study.selected_node
        result = native_result_for(node.position, config.profile)
        entry = NodeEvaluation(node.node_id, node.position.position_hash, config.profile, None,
                               RULES_ID, result.asset_id, result)
        self.analysis.restore((entry,))
        self.analysis.start_current()
        request, = self.runtime.submitted
        partial = replace(result, status="partial", all_candidates=False, candidates=result.candidates[:1])
        self.runtime.replies[request.job_id] = SearchReply(request, partial.status, partial)
        self.analysis.update()
        self.assertEqual(self.analysis.current_reply.result, partial)
        self.assertEqual(self.analysis.evaluations, (entry,))
        self.analysis.start_full()
        self.assertEqual(self.analysis.progress, (1, 3))

    def test_requested_actual_discs_requires_exact_root_for_full_progress_and_resume(self):
        self.study.set_analysis_config(AnalysisConfig(self.profile, visible=True, scoring_id="actual_discs"))
        self.analysis.start_full()
        request, = self.runtime.submitted
        tentative = replace(result_for(request.position), scoring_id="actual_discs", status="incomplete",
                            bound=None, value_kind="terminal_line_disc_difference")
        self.runtime.replies[request.job_id] = SearchReply(request, tentative.status, tentative)
        self.analysis.update()
        self.assertEqual(self.analysis.progress, (0, 3))
        self.assertEqual(self.analysis.evaluations[0].result, tentative)
        self.assertEqual(self.analysis.issues[0].status, "incomplete")

        self.analysis.start_full()
        retry = self.runtime.submitted[-1]
        self.assertEqual(retry.node_id, request.node_id)
        typed = tuple(ExCandidate(item.move, item.score, item.pv, value_kind="exact_disc_difference",
                                  scoring_id="actual_discs", depth=1, bound="exact", completeness="exact")
                      for item in tentative.candidates)
        exact = replace(tentative, status="complete", value_kind="exact_disc_difference", bound="exact",
                        completeness="exact", candidate_range=CandidateRange.ALL_CANDIDATES,
                        legal_count=len(typed), candidates=typed)
        self.runtime.replies[retry.job_id] = SearchReply(retry, exact.status, exact)
        self.analysis.update()
        self.assertEqual(self.analysis.progress, (1, 3))
        self.analysis.start_full()
        self.assertEqual(self.analysis.progress, (1, 3))
        self.assertEqual(self.runtime.submitted[-1].node_id, request.node_id + 1)

    def test_scoreless_actual_discs_stop_keeps_candidate_history_and_requeues_for_full(self):
        self.study.set_analysis_config(AnalysisConfig(self.profile, visible=True, scoring_id="actual_discs"))
        self.study.select_node(0)
        self.runtime.defer_stop = True
        self.analysis.start_current()
        request, = self.runtime.submitted
        self.analysis.stop_current()
        result = result_for(request.position)
        candidates = tuple(ExCandidate(item.move, item.score, item.pv, value_kind="ex_points", scoring_id=result.scoring_id,
                                       depth=1, bound="exact", completeness="estimated") for item in result.candidates)
        result = replace(result, value_kind="uncomputed", scoring_id="actual_discs", status="partial",
                         candidates=candidates, score=None, bound=None, completeness="uncomputed", asset_id="builtin")
        self.runtime.replies[request.job_id] = SearchReply(request, result.status, result)
        self.analysis.update()
        self.assertEqual(self.analysis.current_reply.result, result)
        self.assertEqual(self.analysis.selected_evaluation().result, result)
        self.assertEqual(self.analysis.evaluations[0].asset_id, "builtin")
        self.analysis.start_full()
        self.assertEqual(self.analysis.progress, (0, 3))
        self.assertEqual(self.runtime.submitted[-1].node_id, request.node_id)

    def test_unproved_wdl_timeout_is_saved_displayed_and_exported_without_a_root_score(self):
        import csv
        from types import SimpleNamespace

        from reversi_ex.presentation.research import _reply_label
        from reversi_ex.storage.study_records import load_study_analysis, save_study_analysis

        config = AnalysisConfig.choose("ex", "very_hard", visible=True, scoring_id="wdl")
        self.study.set_analysis_config(config)
        self.analysis.start_current()
        request = self.runtime.submitted[-1]
        base = result_for(request.position)
        moves = tuple(ExCandidate(c.move, c.score, c.pv, value_kind="ex_points", scoring_id="ex_pt_v6_most",
                                  depth=1, bound="exact", completeness="estimated") for c in base.candidates)
        result = replace(base, candidates=moves, scoring_id="wdl", status="incomplete", score=None, bound=None,
                         value_kind="uncomputed", completeness="uncomputed", termination_reason="timeout",
                         legal_count=len(moves), candidate_range=CandidateRange.ALL_CANDIDATES,
                         asset_id=ex_evaluation_asset(config.profile), backend="ex-native-generic-v2",
                         search_policy="ex-v6-controller-1", search_revision="ex-core-r1")
        self.runtime.replies[request.job_id] = SearchReply(request, result.status, result)
        self.analysis.update()
        with TemporaryDirectory() as folder:
            path = Path(folder) / "diagnostics.json"
            save_study_analysis(path, self.study, self.analysis.evaluations)
            entries = load_study_analysis(path, self.study)
            self.assertEqual(entries[0].result, result)
            csv_path = path.with_suffix(".csv")
            export_analysis_csv(csv_path, self.study, entries)
            with csv_path.open(encoding="utf-8-sig", newline="") as stream:
                rows = list(csv.DictReader(stream))
        self.assertEqual([(r["scoring"], r["status"], r["termination_reason"]) for r in rows],
                         [("ex_pt_v6_most", "complete", "timeout")] * len(moves))
        self.assertFalse(any(r["scoring"] == "wdl" and r["value"] for r in rows))
        english = SimpleNamespace(language=lambda _ja, en: en)
        self.assertEqual(_reply_label(english, result.status, None, result), "Incomplete · Time limit reached")
        self.analysis.start_full()
        self.assertEqual(self.analysis.progress[0], 0)

    def test_rules_terminal_is_reusable_without_candidate_coverage_or_readiness(self):
        for engine in ("ex", "egaroucid"):
            with self.subTest(engine=engine):
                study = StudyDocument(parse_legacy_board("BBBB\nBBBB\nB...\n...."))
                config = AnalysisConfig.choose(engine, "easy", visible=True, scoring_id="actual_discs")
                study.set_analysis_config(config)
                runtime = RecordedRuntime()
                analysis = StudyAnalysis(study, runtime)
                terminal = EngineResult((), "terminal_disc_difference", study.selected_node.position.side_to_move,
                                        "actual_discs", "rules", "complete", 0, score=9, bound="exact",
                                        completeness="exact")
                analysis.restore((NodeEvaluation(0, study.selected_node.position.position_hash,
                                                 config.profile, config.scoring_id, RULES_ID, "builtin", terminal),))
                analysis.start_full()
                self.assertEqual(analysis.progress, (1, 1))
                self.assertEqual((runtime.native_preparations, runtime.submitted), ([], []))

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

    def test_best_move_and_wrong_candidate_count_are_not_full_research(self):
        node = self.study.mainline[0]
        self.study.select_node(node.node_id)
        original = result_for(node.position)
        partial = replace(original, candidates=original.candidates[:1], legal_count=len(original.candidates))
        for candidate_range in (CandidateRange.BEST_MOVE, CandidateRange.ALL_CANDIDATES, None):
            with self.subTest(candidate_range=candidate_range):
                result = replace(partial, candidate_range=candidate_range)
                entry = NodeEvaluation(0, node.position.position_hash, self.profile, None, RULES_ID, "builtin", result)
                runtime = RecordedRuntime()
                analysis = StudyAnalysis(self.study, runtime)
                analysis.restore((entry,))
                self.assertIsNone(analysis.selected_evaluation())
                analysis.start_full()
                request = runtime.submitted[0]
                self.assertEqual((request.node_id, request.candidate_range), (0, CandidateRange.ALL_CANDIDATES))
                runtime.replies[request.job_id] = SearchReply(request, result.status, result)
                analysis.update()
                self.assertEqual(analysis.progress, (0, 3))
                self.assertEqual(analysis.issues[0].status, "failed")

    def test_legacy_result_keeps_its_series_when_research_recomputes(self):
        node = self.study.selected_node
        old = replace(legacy_ex_profile("very_hard", engine_version="ex-v2"), budget_ms=1745)
        self.study.set_analysis_profile(old)
        result = replace(result_for(node.position), scoring_id="ex_pt_v2_most")
        entry = NodeEvaluation(node.node_id, node.position.position_hash, old, None, RULES_ID, "builtin", result)
        self.analysis.restore((entry,))
        self.assertEqual(self.analysis.selected_evaluation(), entry)
        self.assertTrue(self.analysis.start_current())
        request = self.runtime.submitted[-1]
        self.assertEqual((request.profile.budget_ms, request.profile.engine_version, request.candidate_range),
                         (1745, EX_ENGINE_VERSION, CandidateRange.ALL_CANDIDATES))
        upgraded = replace(result, candidate_range=CandidateRange.ALL_CANDIDATES,
                           legal_count=len(result.candidates), scoring_id="ex_pt_v3_most",
                           asset_id=ex_evaluation_asset(request.profile))
        self.runtime.replies[request.job_id] = SearchReply(request, upgraded.status, upgraded)
        self.analysis.update()
        historic, current = self.analysis.evaluations
        self.assertEqual(historic, entry)
        self.assertEqual(self.analysis.selected_evaluation(), current)
        self.assertEqual(len(evaluation_series(self.study, (historic, current))), 2)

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
