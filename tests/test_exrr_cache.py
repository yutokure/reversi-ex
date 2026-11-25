from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from reversi_ex.ai.profiles import EX_GEOMETRY_WEIGHTS, resolve_profile
from reversi_ex.ai.result import Candidate, CandidateRange
from reversi_ex.ai.runtime import RULES_ID, SearchRuntime
from reversi_ex.ai.search import search_ex
from reversi_ex.analysis.study_analysis import NodeEvaluation, StudyAnalysis
from reversi_ex.application.configuration import AnalysisConfig
from reversi_ex.domain import initial_position
from reversi_ex.storage.legacy_board import parse_legacy_board
from reversi_ex.storage.study_records import load_study_analysis, save_study_analysis
from reversi_ex.study import StudyDocument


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
        with patch("reversi_ex.ai.ex_core.core_files_present", return_value=False):
            self.assertEqual(study.selected_evaluation(), entry)
            bad = replace(entry, asset_id="foreign", result=replace(entry.result, asset_id="foreign"))
            study.restore((bad,))
            self.assertEqual(study.selected_evaluation(), entry)
        with patch("reversi_ex.ai.ex_core.core_files_present", return_value=True):
            self.assertIsNone(study.selected_evaluation())

    def test_certified_python_candidates_survive_recovery_and_keep_their_identity(self):
        position = parse_legacy_board("#######\n#######\n#BWB.##\n#BW.W##\n#WW.B##\n#W.B.##\n#######\n#######\n#######")
        for scoring in ("wdl", "actual_discs"):
            with self.subTest(scoring=scoring), patch("reversi_ex.ai.ex_core.core_files_present", return_value=True):
                study, entry = self.run_python(position, scoring)
                self.assertEqual(study.selected_evaluation(), entry)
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
