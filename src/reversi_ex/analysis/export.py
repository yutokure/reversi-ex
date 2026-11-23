"""Write a typed analysis CSV for the study's retained results."""

import csv
from pathlib import Path

from reversi_ex.domain import Cell, Color, Coordinate
from reversi_ex.study import StudyDocument

from .series import legal_candidates, score_for, score_unit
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
    nodes = document.nodes
    with Path(path).open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.writer(stream)
        writer.writerow((
            "study_id", "node_id", "position_hash", "rules", "victory", "engine", "engine_version",
            "asset_identity", "difficulty", "profile_fingerprint", "budget_ms", "book_enabled",
            "requested_scoring", "scoring", "value_kind", "unit", "perspective", "source",
            "status", "depth", "bound", "completeness", "mpc_percent", "rank", "move", "value", "pv", "pv_sources",
        ))
        for entry in evaluations:
            node = nodes[entry.node_id]
            if entry.position_hash != node.position.position_hash:
                continue
            profile, result = entry.profile, entry.result
            metadata = (
                document.document_id, node.node_id, entry.position_hash, entry.rules_id, node.position.victory.value,
                profile.engine_id.value, profile.engine_version, entry.asset_id, profile.difficulty_id.value,
                profile.fingerprint, profile.budget_ms, profile.book_enabled, entry.requested_scoring_id,
                result.scoring_id, result.value_kind, score_unit(result), view.name.lower(), result.source,
                result.status,
            )
            for rank, candidate in enumerate(legal_candidates(node.position, result), 1):
                writer.writerow((
                    *metadata[:-2], getattr(candidate, "source", result.source), result.status,
                    getattr(candidate, "depth", result.depth), getattr(candidate, "bound", result.bound),
                    getattr(candidate, "completeness", result.completeness), getattr(candidate, "mpc_percent", None),
                    rank, _coordinate(candidate.move), score_for(candidate.score, result.perspective, view),
                    " ".join(map(_coordinate, candidate.pv)),
                    " ".join(getattr(candidate, "pv_sources", (result.source,) * len(candidate.pv))),
                ))
            if result.score is not None:
                writer.writerow((
                    *metadata, result.depth, result.bound, result.completeness, getattr(result, "mpc_percent", None),
                    None, None, score_for(result.score, result.perspective, view), None, None,
                ))
