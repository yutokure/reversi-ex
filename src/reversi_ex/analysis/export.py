"""Write a typed analysis CSV for the study's retained results."""

import csv
from pathlib import Path

from reversi_ex.domain import Cell, Color, Coordinate
from reversi_ex.study import StudyDocument

from .series import candidate_evaluation, legal_candidates, score_for, score_unit
from .study_analysis import NodeEvaluation


def _coordinate(move: Coordinate) -> str:
    x, y = move
    column = ""
    while x >= 0:
        x, digit = divmod(x, 26)
        column = chr(ord("a") + digit) + column
        x -= 1
    return f"{column}{y + 1}"


def export_analysis_csv(
    path: Path | str, document: StudyDocument, evaluations: tuple[NodeEvaluation, ...],
    *, view: Color = Cell.BLACK,
) -> None:
    with Path(path).open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.writer(stream)
        writer.writerow((
            "study_id", "node_id", "position_hash", "rules", "victory", "engine", "engine_version",
            "asset_identity", "difficulty", "profile_fingerprint", "budget_ms", "book_enabled",
            "requested_scoring", "scoring", "value_kind", "unit", "perspective", "source",
            "status", "depth", "bound", "completeness", "mpc_percent", "rank", "move", "value", "pv", "pv_sources",
            "candidate_range", "legal_move_count", "pv_complete", "selective", "profile_version",
            "backend", "branch_retired", "actual_engine_version", "search_policy", "termination_reason", "search_revision",
        ))
        for entry in evaluations:
            node = document.node_by_id(entry.node_id)
            if entry.position_hash != node.position.position_hash:
                continue
            profile, result = entry.profile, entry.result
            retired = document.is_retired(node.node_id)
            metadata = (
                document.document_id, node.node_id, entry.position_hash, entry.rules_id, node.position.victory.value,
                profile.engine_id.value, profile.engine_version, entry.asset_id, profile.difficulty_id.value,
                profile.fingerprint, profile.budget_ms, profile.book_enabled, entry.requested_scoring_id,
            )
            for rank, candidate in enumerate(legal_candidates(node.position, result), 1):
                value = candidate_evaluation(result, candidate)
                writer.writerow((
                    *metadata, value.scoring_id, value.value_kind, value.unit, view.name.lower(), value.source,
                    value.status, value.depth, value.bound, value.completeness, value.mpc_percent,
                    rank, _coordinate(candidate.move), score_for(value.score, value.perspective, view),
                    " ".join(map(_coordinate, candidate.pv)), " ".join(value.pv_sources),
                    result.candidate_range, result.legal_count, value.pv_complete, value.selective, profile.profile_version,
                    value.backend, retired, entry.actual_engine_version, result.search_policy, result.termination_reason, result.search_revision,
                ))
            if result.score is not None:
                writer.writerow((
                    *metadata, result.scoring_id, result.value_kind, score_unit(result), view.name.lower(), result.source,
                    result.status, result.depth, result.bound, result.completeness, getattr(result, "mpc_percent", None),
                    None, None, score_for(result.score, result.perspective, view), None, None,
                    result.candidate_range, result.legal_count, result.pv_complete, result.selective, profile.profile_version,
                    result.backend, retired, entry.actual_engine_version, result.search_policy, result.termination_reason, result.search_revision,
                ))
