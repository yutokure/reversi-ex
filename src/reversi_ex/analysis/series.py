"""Extract comparable points, candidate lines and improvements for research."""

from collections import defaultdict
from dataclasses import dataclass, replace

from reversi_ex.ai.result import Candidate, EngineResult
from reversi_ex.domain import Cell, Color, IllegalMove, Position, Victory, apply_move, resolve_turn
from reversi_ex.study import StudyDocument

from .study_analysis import NodeEvaluation


_UNITS = {
    "ex_points": "pt",
    "egaroucid_disc_difference": "discs",
    "exact_disc_difference": "discs",
    "confirmed_disc_difference": "discs",
    "terminal_disc_difference": "discs",
}


def score_unit(result: EngineResult) -> str:
    return _UNITS.get(result.value_kind, result.value_kind)


def score_for(score: int, perspective: Color, view: Color) -> int:
    return score if perspective is view else -score


def legal_candidates(position: Position, result: EngineResult) -> tuple[Candidate, ...]:
    """Keep legal placements and omit invalid continuations before display."""
    if result.value_kind == "uncomputed" or result.source in ("fallback", "none"):
        return ()
    turn = resolve_turn(position)
    if turn.result is not None:
        return ()
    candidates = []
    seen = set()
    for candidate in result.candidates:
        try:
            after, _ = apply_move(turn.position, candidate.move)
        except IllegalMove:
            continue
        if candidate.move in seen:
            continue
        seen.add(candidate.move)
        pv = candidate.pv
        if pv:
            try:
                if pv[0] != candidate.move:
                    raise IllegalMove("PV must begin with the candidate.")
                for move in pv[1:]:
                    turn_after = resolve_turn(after)
                    if turn_after.result is not None:
                        raise IllegalMove("PV continues beyond the end of the game.")
                    after, _ = apply_move(turn_after.position, move)
            except IllegalMove:
                extra = {"pv_sources": ()} if hasattr(candidate, "pv_sources") else {}
                candidate = replace(candidate, pv=(), **extra)
        candidates.append(candidate)
    return tuple(candidates)


@dataclass(frozen=True, slots=True)
class EvaluationPoint:
    index: int
    node_id: int
    value: int


@dataclass(frozen=True, slots=True)
class EvaluationSeries:
    key: tuple
    label: str
    unit: str
    points: tuple[EvaluationPoint, ...]


def evaluation_series(
    document: StudyDocument, evaluations: tuple[NodeEvaluation, ...], *, view: Color = Cell.BLACK,
) -> tuple[EvaluationSeries, ...]:
    mainline = {node.node_id: (index, node) for index, node in enumerate(document.mainline)}
    grouped = defaultdict(list)
    labels = {}
    for entry in evaluations:
        if entry.node_id not in mainline:
            continue
        index, node = mainline[entry.node_id]
        result = entry.result
        if (
            entry.position_hash != node.position.position_hash or result.score is None
            or result.bound in ("upper", "lower") or result.value_kind not in _UNITS
        ):
            continue
        profile = entry.profile
        key = (*entry.key[2:], node.position.victory.value)
        value = score_for(result.score, result.perspective, view)
        grouped[key].append(EvaluationPoint(index, node.node_id, value))
        labels[key] = (
            f"{profile.engine_id.value} {profile.difficulty_id.value} · {result.scoring_id} · "
            f"{result.source} · {profile.budget_ms}ms · {profile.engine_version}",
            score_unit(result),
        )
    return tuple(
        EvaluationSeries(key, *labels[key], tuple(sorted(points, key=lambda point: point.index)))
        for key, points in grouped.items()
    )


@dataclass(frozen=True, slots=True)
class Improvement:
    node_id: int
    played: tuple[int, int]
    better: tuple[int, int]
    difference: int
    unit: str
    exact: bool
    scoring_id: str


def improvements(document: StudyDocument, evaluations: tuple[NodeEvaluation, ...]) -> tuple[Improvement, ...]:
    line = document.mainline
    played_moves = {parent.node_id: child.move for parent, child in zip(line, line[1:]) if child.move is not None}
    suggestions = []
    for entry in evaluations:
        result = entry.result
        played = played_moves.get(entry.node_id)
        if (
            played is None or result.bound not in ("exact", "unreported") or result.source != "search"
            or result.depth is None or result.value_kind not in _UNITS
            or not getattr(result, "all_candidates", True)
        ):
            continue
        node = line[entry.node_id]
        if entry.position_hash != node.position.position_hash:
            continue
        candidates = legal_candidates(node.position, result)
        if not candidates:
            continue
        best = candidates[0]
        actual = next((candidate for candidate in candidates if candidate.move == played), None)
        if actual is None or best.move == played:
            continue
        if any(
            getattr(candidate, "bound", result.bound) != result.bound
            or getattr(candidate, "depth", None) not in (None, result.depth)
            or getattr(candidate, "source", None) not in (None, result.source)
            or getattr(candidate, "mpc_percent", None) != getattr(result, "mpc_percent", None)
            for candidate in (best, actual)
        ):
            continue
        mover = resolve_turn(node.position).position.side_to_move
        difference = score_for(best.score - actual.score, result.perspective, mover)
        if node.position.victory is Victory.LEAST and score_unit(result) == "discs":
            difference = -difference
        if difference > 0:
            suggestions.append(Improvement(
                node.node_id, played, best.move, difference, score_unit(result),
                result.completeness == "exact" and score_unit(result) == "discs", result.scoring_id,
            ))
    return tuple(sorted(suggestions, key=lambda suggestion: (suggestion.node_id, suggestion.scoring_id)))
