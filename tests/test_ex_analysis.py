import csv
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from reversi_ex.ai.profiles import resolve_profile
from reversi_ex.ai.runtime import RULES_ID
from reversi_ex.ai.search import search_ex
from reversi_ex.analysis.export import export_analysis_csv
from reversi_ex.analysis.series import evaluation_series, improvements
from reversi_ex.analysis.study_analysis import NodeEvaluation
from reversi_ex.application.match import MatchSession
from reversi_ex.domain import Cell, Victory
from reversi_ex.storage.legacy_board import parse_legacy_board
from reversi_ex.study import StudyDocument


def _evaluation(node, profile):
    return NodeEvaluation(
        node.node_id, node.position.position_hash, profile, None, RULES_ID, "builtin",
        search_ex(node.position, profile),
    )


class ExAnalysisTest(unittest.TestCase):
    def test_csv_types_each_rank_and_keeps_the_unresolved_root_distinct(self):
        position = parse_legacy_board("#.###\nBW.WB\n#B###\n#####", side_to_move=Cell.WHITE)
        document = StudyDocument(position)
        node = document.selected_node
        entry = _evaluation(node, resolve_profile("ex", "very_easy"))
        entry = replace(entry, result=replace(entry.result, status="partial"))
        with TemporaryDirectory() as directory:
            path = Path(directory) / "analysis.csv"
            export_analysis_csv(path, document, (entry,), view=Cell.WHITE)
            with path.open(encoding="utf-8-sig", newline="") as stream:
                exact, shallow, root = tuple(csv.DictReader(stream))
        fields = ("rank", "move", "value", "value_kind", "unit", "bound", "completeness", "status")
        self.assertEqual(tuple(exact[field] for field in fields),
                         ("1", "c2", "-6", "exact_disc_difference", "discs", "exact", "exact", "complete"))
        self.assertEqual(tuple(shallow[field] for field in fields),
                         ("2", "b1", "-114", "ex_points", "pt", "exact", "estimated", "complete"))
        self.assertEqual(tuple(root[field] for field in fields),
                         ("", "", "-6", "terminal_line_disc_difference", "discs", "", "estimated", "partial"))
        self.assertEqual((exact["pv"], exact["pv_sources"], exact["asset_identity"]), ("c2", "search", "builtin"))

    def test_series_split_exact_and_heuristic_by_node_and_profile(self):
        position = parse_legacy_board("#.###\nBW.WB\n#B###\n#####", victory=Victory.LEAST)
        session = MatchSession("mixed-score", position)
        session.submit_move((1, 0))
        document = StudyDocument.from_match(session)
        shallow, exact_node = document.mainline[:2]
        very_easy, easy = (resolve_profile("ex", difficulty) for difficulty in ("very_easy", "easy"))
        entries = (_evaluation(shallow, very_easy), _evaluation(exact_node, very_easy), _evaluation(shallow, easy))
        series = evaluation_series(document, entries)
        self.assertEqual(
            [(series.unit, [(point.node_id, point.value) for point in series.points]) for series in series],
            [("pt", [(shallow.node_id, -214)]), ("discs", [(exact_node.node_id, 7)]),
             ("discs", [(shallow.node_id, 6)])],
        )

        # Playing the proved six-disc line at depth one cannot be compared
        # numerically with the first-ranked candidate's heuristic points.
        alternative = MatchSession("mixed-score-alternative", position)
        alternative.submit_move((2, 1))
        study = StudyDocument.from_match(alternative)
        entry = _evaluation(study.mainline[0], very_easy)
        self.assertEqual(improvements(study, (entry,)), ())
