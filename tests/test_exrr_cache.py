import csv
from dataclasses import replace
import json
import os
from pathlib import Path
from shutil import copyfile
from time import monotonic, sleep
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from reversi_ex.ai.profiles import EX_GEOMETRY_WEIGHTS, resolve_profile
from reversi_ex.ai.result import Candidate, CandidateRange
from reversi_ex.ai.runtime import RULES_ID, SearchKind, SearchReply, SearchRequest, SearchRuntime
from reversi_ex.ai.search import search_ex
from reversi_ex.analysis.export import export_analysis_csv
from reversi_ex.analysis.series import evaluation_series
from reversi_ex.analysis.study_analysis import NodeEvaluation, StudyAnalysis
from reversi_ex.application.configuration import AnalysisConfig
from reversi_ex.domain import Cell, Victory, initial_position
from reversi_ex.storage.legacy_board import parse_legacy_board
from reversi_ex.storage.study_records import load_study_analysis, save_study_analysis
from reversi_ex.study import StudyDocument
from reversi_ex.study.standard import parse_standard_transcript


class ExBackendCacheTest(TestCase):
    def setUp(self):
        self.profile = resolve_profile("ex", "very_hard")
        self.runtime = SearchRuntime()
        self.addCleanup(self.runtime.close)

    def run_python(self, position, scoring=None, depth=None):
        doc = StudyDocument(position)
        doc.set_analysis_config(AnalysisConfig(self.profile, scoring_id=scoring))
        study = StudyAnalysis(doc, self.runtime)
        with patch("reversi_ex.ai.native_search.available_core", return_value=None):
            result = search_ex(position, self.profile, fixed_depth=depth, scoring_id=scoring,
                               candidate_range=CandidateRange.ALL_CANDIDATES)
        entry = NodeEvaluation(0, position.position_hash, self.profile, scoring, RULES_ID, result.asset_id, result)
        study.restore((entry,))
        return study, entry

    def test_estimate_reused_only_while_fallback_is_expected(self):
        study, entry = self.run_python(initial_position(), depth=2)
        self.assertEqual((entry.actual_engine_version, entry.result.backend, entry.asset_id),
                         ("ex-v3", "ex-python-fallback", EX_GEOMETRY_WEIGHTS))
        with patch("reversi_ex.ai.runtime.core_installation", return_value=()):
            self.assertEqual(study.selected_evaluation(), entry)
            bad = replace(entry, asset_id="foreign", result=replace(entry.result, asset_id="foreign"))
            study.restore((bad,))
            self.assertEqual(study.selected_evaluation(), entry)
        with patch("reversi_ex.ai.runtime.core_installation", return_value=(("test", 1, 1, 1, 1),)):
            self.assertIsNone(study.selected_evaluation())

    def test_old_estimate_and_policy_or_revision_changes_remain_in_history(self):
        study, entry = self.run_python(initial_position(), depth=2)
        self.assertEqual((entry.result.search_policy, entry.result.search_revision), ("ex-python-pvs", "ex-python-r1"))
        with TemporaryDirectory() as directory:
            path = Path(directory) / "saved.json"
            save_study_analysis(path, study.document, (entry,))
            saved = json.loads(path.read_text())
            del saved["evaluations"][0]["result"]["search_revision"]
            path.write_text(json.dumps(saved))
            old, = load_study_analysis(path, study.document)
            self.assertIsNone(old.result.search_revision)
            changed = replace(entry, result=replace(entry.result, search_revision="ex-python-r2"))
            alternate = replace(entry, result=replace(entry.result, search_policy="other-policy"))
            study.clear()
            study.restore((old, changed, alternate))
            with patch("reversi_ex.ai.runtime.core_installation", return_value=()):
                self.assertIsNone(study.selected_evaluation())
                study.restore((entry,))
                self.assertEqual(study.selected_evaluation(), entry)
            series = evaluation_series(study.document, study.evaluations)
            self.assertEqual(len(series), 4)
            self.assertEqual({(s.search_policy, s.search_revision) for s in series},
                             {(e.result.search_policy, e.result.search_revision) for e in study.evaluations})
            target = Path(directory) / "export.csv"
            export_analysis_csv(target, study.document, study.evaluations)
            with target.open(encoding="utf-8-sig", newline="") as stream:
                rows = list(csv.DictReader(stream))
            for root_rows in (True, False):
                self.assertEqual({r["search_revision"] for r in rows if (r["rank"] == "") == root_rows},
                                 {"", "ex-python-r1", "ex-python-r2"})

    def test_cold_research_worker_identifies_estimates_before_resuming_the_line(self):
        library = os.environ.get("REVERSI_EX_NATIVE_CORE")
        if not library:
            self.skipTest("Supply a built EX core to verify the live installation.")
        profile = replace(self.profile, level=2)
        document = parse_standard_transcript("f5d6")
        document.set_analysis_config(AnalysisConfig(profile))
        analysis = StudyAnalysis(document, self.runtime)
        entries = []
        for node in document.mainline:
            result = search_ex(node.position, profile, fixed_depth=2)
            if result.search_revision is None:
                self.skipTest("The supplied historical core does not export its search revision.")
            entries.append(NodeEvaluation(node.node_id, node.position.position_hash, profile, None, RULES_ID,
                                          result.asset_id, result))
        analysis.restore(tuple(entries))
        self.assertIsNone(analysis.selected_evaluation())
        with patch.object(self.runtime, "submit", wraps=self.runtime.submit) as submit:
            analysis.start_full()
            deadline = monotonic() + 5
            while analysis.full_pending and monotonic() < deadline:
                analysis.update()
                sleep(.005)
            self.assertEqual(analysis.progress, (3, 3))
            self.assertEqual(submit.call_count, 1)
        self.assertEqual(analysis.selected_evaluation(), entries[-1])
        other_backend = "ex-native-avx2-v2" if result.backend == "ex-native-generic-v2" else "ex-native-generic-v2"
        analysis.clear()
        for changes in (dict(backend=other_backend), dict(search_policy="ex-research-16"),
                        dict(search_revision="another-version"), dict(search_revision=None)):
            analysis.restore((replace(entries[-1], result=replace(result, **changes)),))
        self.assertIsNone(analysis.selected_evaluation())

    def test_certified_python_candidates_survive_recovery_and_keep_their_identity(self):
        position = parse_legacy_board("#######\n#######\n#BWB.##\n#BW.W##\n#WW.B##\n#W.B.##\n#######\n#######\n#######")
        for scoring in ("wdl", "actual_discs"):
            with self.subTest(scoring=scoring), patch("reversi_ex.ai.runtime.core_installation", return_value=(("test", 1, 1, 1, 1),)):
                study, entry = self.run_python(position, scoring)
                self.assertEqual(study.selected_evaluation(), entry)
                historical = replace(entry, result=replace(entry.result, search_revision=None, search_policy=None))
                study.clear()
                study.restore((historical,))
                self.assertEqual(study.selected_evaluation(), historical)
                study.clear()
                study.restore((entry,))
                with TemporaryDirectory() as root:
                    path = Path(root) / "proof.json"
                    save_study_analysis(path, study.document, study.evaluations)
                    self.assertEqual(load_study_analysis(path, study.document), (entry,))
                study.start_full()
                self.assertEqual((study.progress, study.full_pending), ((1, 1), False))
                study.document.set_analysis_config(AnalysisConfig(self.profile, scoring_id=(
                    "wdl" if scoring == "actual_discs" else "actual_discs"
                )))
                self.assertIsNone(study.selected_evaluation())
                # Old saves may contain a root proof alongside untyped siblings.
                legacy = replace(entry.result, candidate_range=None, legal_count=None,
                                 candidates=tuple(Candidate(c.move, c.score, c.pv) for c in entry.result.candidates))
                study.document.set_analysis_config(AnalysisConfig(self.profile, scoring_id=scoring))
                study.clear()
                study.restore((replace(entry, result=legacy),))
                self.assertIsNone(study.selected_evaluation())
                broken = replace(entry.result.candidates[-1], bound="upper")
                bad = replace(entry, result=replace(entry.result, candidates=(*entry.result.candidates[:-1], broken)))
                study.document.set_analysis_config(AnalysisConfig(self.profile, scoring_id=scoring))
                study.clear()
                study.restore((bad,))
                self.assertIsNone(study.selected_evaluation())

    def test_corrupt_library_fallback_reused_until_replaced(self):
        original = os.environ.get("REVERSI_EX_NATIVE_CORE")
        profile = replace(self.profile, level=2)
        doc = StudyDocument(initial_position(), analysis_config=AnalysisConfig(profile))
        analysis = StudyAnalysis(doc, self.runtime)

        def analyze():
            analysis.start_current()
            deadline = monotonic() + 6
            while analysis.current_pending and monotonic() < deadline:
                analysis.update()
                sleep(0.005)
            self.assertFalse(analysis.current_pending)
            return analysis.current_reply.result

        with TemporaryDirectory() as directory:
            path = Path(directory) / ("core.dll" if os.name == "nt" else "core.so")
            path.write_bytes(b"broken library")
            with patch.dict(os.environ, REVERSI_EX_NATIVE_CORE=str(path)):
                try:
                    result = analyze()
                    self.assertEqual(result.backend, "ex-python-fallback")
                    self.assertEqual(analysis.selected_evaluation().result, result)
                    if original and Path(original).is_file():
                        copyfile(original, path)
                    else:
                        path.write_bytes(b"changed library")
                    self.assertIsNone(analysis.selected_evaluation())
                    result = analyze()
                    if original and Path(original).is_file():
                        self.assertTrue(result.backend.startswith("ex-native-"), result)
                        if result.search_revision is None:
                            self.assertIsNone(analysis.selected_evaluation())
                        else:
                            self.assertEqual(analysis.selected_evaluation().result, result)
                    else:
                        # The second load still failed. A deeper first checkpoint can prevail.
                        active = analysis.selected_evaluation().result
                        self.assertEqual(active.backend, "ex-python-fallback")
                        self.assertGreaterEqual(active.depth, result.depth)
                finally:
                    self.runtime.close()
                    self.assertTrue(self.runtime.wait_closed(4))

    def test_stopped_shallow_iteration_preserves_deeper_saved_evaluation(self):
        doc = StudyDocument(initial_position(), analysis_config=AnalysisConfig(self.profile))
        analysis = StudyAnalysis(doc, self.runtime)
        pos = doc.initial_position
        req = SearchRequest(SearchKind.ANALYSIS, doc.document_id, 0, 0, pos, self.profile, 0, pos.side_to_move)
        with patch("reversi_ex.ai.native_search.available_core", return_value=None):
            deep = search_ex(pos, self.profile, fixed_depth=4)
            shallow = replace(search_ex(pos, self.profile, fixed_depth=1), status="partial")
        self.assertTrue(analysis._record(SearchReply(req, deep.status, deep)))
        self.assertTrue(analysis._record(SearchReply(req, shallow.status, shallow)))
        self.assertEqual([e.result for e in analysis.evaluations], [deep])
        analysis.clear()
        self.assertTrue(analysis._record(SearchReply(req, shallow.status, shallow)))
        self.assertFalse(analysis._completed_for_full(shallow, doc.analysis_config, doc.selected_node))

    def test_saved_complete_pv_must_agree_with_terminal_score(self):
        rows = "#######\n#######\n#BWB.##\n#BW.W##\n#WW.B##\n#W.B.##\n#######\n#######\n#######"
        for rule in Victory:
            for side in (Cell.BLACK, Cell.WHITE):
                for scoring in ("wdl", "actual_discs"):
                    with self.subTest(rule=rule, side=side, scoring=scoring), TemporaryDirectory() as directory:
                        position = parse_legacy_board(rows, victory=rule, side_to_move=side)
                        study, entry = self.run_python(position, scoring)
                        path = Path(directory) / "saved.json"
                        save_study_analysis(path, study.document, (entry,))
                        self.assertEqual(load_study_analysis(path, study.document), (entry,))
                        content = json.loads(path.read_text())
                        candidate = content["evaluations"][0]["result"]["candidates"][-1]
                        self.assertTrue(candidate["pv_complete"])
                        candidate["score"] = 0 if candidate["score"] else 1
                        path.write_text(json.dumps(content))
                        with self.assertRaisesRegex(ValueError, "principal variation"):
                            load_study_analysis(path, study.document)
                        # A legal prefix may accompany an independently proven value.
                        candidate["pv"] = candidate["pv"][:1]
                        candidate["pv_complete"] = False
                        candidate["score"] = entry.result.candidates[-1].score
                        path.write_text(json.dumps(content))
                        self.assertFalse(load_study_analysis(path, study.document)[0].result.candidates[-1].pv_complete)
