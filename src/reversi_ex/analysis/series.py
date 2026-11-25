"""Extract comparable points, candidate lines and improvements for research."""

from collections import defaultdict
from dataclasses import dataclass, replace

from reversi_ex.ai.profiles import EngineId
from reversi_ex.ai.result import Candidate, EngineResult, ExCandidate
from reversi_ex.domain import Cell, Color, IllegalMove, Position, Victory, apply_move, resolve_turn
from reversi_ex.study import StudyDocument, StudyNode

from .study_analysis import NodeEvaluation, ex_all_candidates


_UNITS = {
    "ex_points": "pt",
    "egaroucid_disc_difference": "discs",
    "exact_disc_difference": "discs",
    "confirmed_disc_difference": "discs",
    "terminal_disc_difference": "discs",
    "win_draw_loss": "wdl",
}


def score_unit(result: EngineResult) -> str:
    return _score_unit(result.value_kind)


def _score_unit(value_kind: str) -> str:
    if value_kind == "terminal_line_disc_difference":
        return "discs"
    return _UNITS.get(value_kind, value_kind)


@dataclass(frozen=True, slots=True)
class CandidateEvaluation:
    score: int
    value_kind: str
    unit: str
    perspective: Color
    scoring_id: str
    source: str
    status: str
    depth: int | None
    bound: str | None
    completeness: str | None
    asset_id: str | None
    mpc_percent: float | None
    pv_sources: tuple[str, ...]
    pv_complete: bool | None
    selective: bool
    backend: str | None = None


def candidate_evaluation(result: EngineResult, candidate: Candidate) -> CandidateEvaluation:
    """Resolve a candidate's score and PV metadata, including older root-typed results."""
    kind = getattr(candidate, "value_kind", result.value_kind)
    source = getattr(candidate, "source", result.source)
    return CandidateEvaluation(
        score=candidate.score,
        value_kind=kind,
        unit=_score_unit(kind),
        perspective=result.perspective,
        scoring_id=getattr(candidate, "scoring_id", result.scoring_id),
        source=source,
        status="complete" if isinstance(candidate, ExCandidate) else getattr(candidate, "status", result.status),
        depth=getattr(candidate, "depth", result.depth),
        bound=getattr(candidate, "bound", result.bound),
        completeness=getattr(candidate, "completeness", result.completeness),
        asset_id=getattr(candidate, "asset_id", result.asset_id),
        mpc_percent=getattr(candidate, "mpc_percent", getattr(result, "mpc_percent", None)),
        pv_sources=getattr(candidate, "pv_sources", (source,) * len(candidate.pv)),
        pv_complete=getattr(candidate, "pv_complete", None),
        selective=result.selective,
        backend=result.backend,
    )


def score_for(score: int, perspective: Color, view: Color) -> int:
    return score if perspective is view else -score


def legal_candidates(position: Position, result: EngineResult) -> tuple[Candidate, ...]:
    """Keep legal placements and omit invalid continuations before display."""
    if result.source in ("fallback", "none"):
        return ()
    turn = resolve_turn(position)
    if turn.result is not None:
        return ()
    candidates = []
    seen = set()
    for candidate in result.candidates:
        if result.value_kind == "uncomputed" and not isinstance(candidate, ExCandidate):
            continue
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
                if isinstance(candidate, ExCandidate) and candidate.pv_complete is True:
                    if (candidate.completeness == "exact" and candidate.bound == "exact"
                            and candidate.value_kind in ("exact_disc_difference", "win_draw_loss")):
                        terminal = resolve_turn(after).result
                        if terminal is None:
                            raise IllegalMove("A complete proven PV must reach game end.")
                        score = terminal.counts.black - terminal.counts.white
                        if result.perspective is Cell.WHITE:
                            score = -score
                        if candidate.value_kind == "win_draw_loss":
                            score = (score > 0) - (score < 0)
                            if position.victory is Victory.LEAST:
                                score = -score
                        if score != candidate.score:
                            raise IllegalMove("The terminal PV disagrees with the saved candidate score.")
                    elif len(pv) != candidate.depth and resolve_turn(after).result is None:
                        raise IllegalMove("A complete PV must reach the search horizon or game end.")
            except IllegalMove:
                extra = {"pv_sources": ()} if hasattr(candidate, "pv_sources") else {}
                if isinstance(candidate, ExCandidate) and candidate.pv_complete is not None:
                    extra["pv_complete"] = False
                candidate = replace(candidate, pv=(), **extra)
        elif isinstance(candidate, ExCandidate) and candidate.pv_complete is True:
            candidate = replace(candidate, pv_complete=False)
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
    backend: str | None = None
    selective: bool = False
    search_revision: str | None = None
    search_policy: str | None = None


def evaluation_series(
    document: StudyDocument, evaluations: tuple[NodeEvaluation, ...], *, view: Color = Cell.BLACK,
    line: tuple[StudyNode, ...] | None = None,
) -> tuple[EvaluationSeries, ...]:
    if line is None:
        line = document.mainline
    positions = {node.node_id: (index, node) for index, node in enumerate(line)}
    grouped = defaultdict(list)
    labels = {}
    for entry in evaluations:
        if entry.node_id not in positions:
            continue
        index, node = positions[entry.node_id]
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
            f"{result.source} · {profile.budget_ms}ms · {entry.actual_engine_version} · {result.search_revision or '?'}",
            score_unit(result),
            result.backend, result.selective, result.search_revision, result.search_policy,
        )
    return tuple(
        EvaluationSeries(key, label, unit, tuple(sorted(grouped[key], key=lambda point: point.index)),
                         backend, selective, revision, policy)
        for key, (label, unit, backend, selective, revision, policy) in labels.items()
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


def improvements(
    document: StudyDocument, evaluations: tuple[NodeEvaluation, ...], *, line: tuple[StudyNode, ...] | None = None,
) -> tuple[Improvement, ...]:
    if line is None:
        line = document.mainline
    played_moves = {
        parent.node_id: (parent, child.move)
        for parent, child in zip(line, line[1:]) if child.move is not None
    }
    suggestions = []
    for entry in evaluations:
        result = entry.result
        current = played_moves.get(entry.node_id)
        if (
            current is None or result.bound not in ("exact", "unreported") or result.source != "search"
            or result.depth is None or result.score is None or result.value_kind not in _UNITS
            or score_unit(result) == "wdl"
            or not getattr(result, "all_candidates", True)
        ):
            continue
        node, played = current
        if entry.position_hash != node.position.position_hash:
            continue
        if entry.profile.engine_id is EngineId.EX and not ex_all_candidates(node.position, result):
            continue
        candidates = legal_candidates(node.position, result)
        if not candidates or candidates[0].move != result.candidates[0].move or candidates[0].score != result.score:
            continue
        best = candidates[0]
        actual = next((candidate for candidate in candidates if candidate.move == played), None)
        if actual is None or best.move == played:
            continue
        best_value, actual_value = (candidate_evaluation(result, candidate) for candidate in (best, actual))
        # Native roots describe the search mode's completion. Their candidates
        # describe whether each value is estimated or exact.
        proof = "exact" if result.completeness == "exact" and not result.selective else "estimated"
        if any(
            value.value_kind != result.value_kind or value.scoring_id != result.scoring_id
            or value.bound != result.bound or value.depth != result.depth
            or value.source != result.source or value.completeness != proof
            or value.asset_id != result.asset_id or value.mpc_percent != getattr(result, "mpc_percent", None)
            for value in (best_value, actual_value)
        ):
            continue
        mover = resolve_turn(node.position).position.side_to_move
        difference = score_for(best.score - actual.score, result.perspective, mover)
        if node.position.victory is Victory.LEAST and score_unit(result) == "discs":
            difference = -difference
        if difference > 0:
            suggestions.append(Improvement(
                node.node_id, played, best.move, difference, score_unit(result),
                proof == "exact" and score_unit(result) == "discs", result.scoring_id,
            ))
    return tuple(sorted(suggestions, key=lambda suggestion: (suggestion.node_id, suggestion.scoring_id)))
