"""Budgeted EX search using the domain's legal moves and turn rules."""

from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from time import monotonic
from typing import NamedTuple

from ..domain.board import Cell, Color, Coordinate, Position, Victory, opponent
from ..domain.rules import Move, move_at
from .profiles import EX_ENGINE_VERSIONS, DifficultyId, EngineId, EngineProfile
from .result import EX_POINT_LIMIT, Candidate, CandidateRange, EngineResult, ExCandidate

_WIN_VALUE = EX_POINT_LIMIT + 1
_INFINITY = 16384
_TABLE_LIMIT = 8192
_TABLE_BOARD_BYTES = 2 * 1024 * 1024
_DISC_SCORING = "actual_discs"
# Opposite directions in BoardTopology.neighbors.
_AXES = ((0, 1), (2, 3), (4, 7), (5, 6))


def _terminal_value(utility: int) -> int:
    if utility:
        return utility + (_WIN_VALUE if utility > 0 else -_WIN_VALUE)
    return 0


def _disc_difference(value: int, victory: Victory) -> int:
    if value:
        value -= _WIN_VALUE if value > 0 else -_WIN_VALUE
    return -value if victory is Victory.LEAST else value


class _Line(NamedTuple):
    utility: int
    pv: tuple[Coordinate, ...]
    terminal: bool
    solved: bool


@dataclass(frozen=True, slots=True)
class _Entry:
    depth: int
    line: _Line
    bound: str


class _SearchStopped(Exception):
    pass


class _Search:
    def __init__(
        self, position: Position, deadline: float, cancelled: Callable[[], bool] | None,
        *, legacy_evaluation: bool,
    ) -> None:
        self.topology = position.topology
        self.stones = bytearray(position.stones)
        self.victory = position.victory
        self.deadline = deadline
        self.cancelled = cancelled
        self.legacy_evaluation = legacy_evaluation
        width, height = self.topology.width, self.topology.height
        self.corners = (0, width - 1, width * (height - 1), width * height - 1)
        self.anchors: set[int] = set()
        self.frontier: set[int] = set()
        for index, neighbors in enumerate(self.topology.neighbors):
            if index % 64 == 0:
                self.check_cancelled()
            if self.topology.wall_mask[index]:
                continue
            # A capture needs room on both sides along at least one axis.
            if all(neighbors[a] == -1 or neighbors[b] == -1 for a, b in _AXES):
                self.anchors.add(index)
            if self.stones[index]:
                self.frontier.update(n for n in neighbors if n != -1 and not self.stones[n])
        # Geometry, rules and evaluation settings are fixed for this search.
        self.table: dict[tuple[bytes, Color], _Entry] = {}
        self.table_limit = min(_TABLE_LIMIT, _TABLE_BOARD_BYTES // len(self.stones))

    def check_cancelled(self) -> None:
        if self.cancelled is not None and self.cancelled():
            raise _SearchStopped("cancelled")

    def check_stop(self) -> None:
        self.check_cancelled()
        if monotonic() >= self.deadline:
            raise _SearchStopped("timeout")

    def iter_moves(self, side: Color, *, fallback: bool = False) -> Iterator[Move]:
        # The root must settle passes/terminal states and find one legal fallback
        # even if the budget is already exhausted. This scan remains cancellable.
        check = self.check_cancelled if fallback else self.check_stop
        for offset, index in enumerate(sorted(self.frontier)):
            if offset % 16 == 0:
                check()
            move = move_at(self.topology, self.stones, self.topology.coordinates(index), side)
            if move is not None:
                yield move
        check()

    def moves(self, side: Color) -> list[Move]:
        return list(self.iter_moves(side))

    def disc_difference(self, side: Color, other: Color) -> int:
        return self.stones.count(side) - self.stones.count(other)

    def evaluate(self, side: Color, other: Color, mobility: int) -> int:
        own_count, other_count = self.stones.count(side), self.stones.count(other)
        discs = own_count - other_count
        if self.legacy_evaluation:
            corners = sum(
                (self.stones[index] == side) - (self.stones[index] == other)
                for index in self.corners
            )
            if self.victory is Victory.LEAST:
                value = -2 * discs - 18 * corners + 3 * mobility
            else:
                value = discs + 24 * corners + 8 * mobility
        else:
            value = self.evaluate_features(side, other, mobility, discs, own_count + other_count)
        return max(-EX_POINT_LIMIT, min(EX_POINT_LIMIT, value))

    def evaluate_features(self, side: Color, other: Color, mobility: int, discs: int, occupied: int) -> int:
        anchors = sum(
            (self.stones[index] == side) - (self.stones[index] == other)
            for index in self.anchors
        )
        exposure = potential = anchor_risk = 0
        for offset, index in enumerate(self.frontier):
            if offset % 32 == 0:
                self.check_stop()
            neighbors = [self.stones[n] for n in self.topology.neighbors[index] if n != -1]
            own, theirs = neighbors.count(side), neighbors.count(other)
            exposure += own - theirs
            potential += (theirs > 0) - (own > 0)
            if index in self.anchors:
                anchor_risk += own - theirs

        # The occupied area and its frontier govern the phase, including on
        # edited maps with large empty regions disconnected by walls.
        active = occupied + 2 * len(self.frontier)
        if self.victory is Victory.LEAST:
            disc_weight = 4 + 3 * occupied // active
            # Give the opponent accessible discs and avoid keeping permanent ones.
            # Some mobility lets us choose how many discs we have to take.
            return -disc_weight * discs - 50 * anchors + exposure + 8 * mobility
        disc_weight = 1 + 3 * occupied // active
        return disc_weight * discs + 24 * anchors - exposure + potential + 8 * mobility - 2 * anchor_risk

    def move_priority(self, move: Move) -> bool:
        anchored = self.topology.index_at(move.coordinate) in self.anchors
        return anchored == (self.victory is Victory.LEAST)

    def play(
        self, move: Move, side: Color, other: Color, depth: int, alpha: int, beta: int
    ) -> _Line:
        index = self.topology.index_at(move.coordinate)
        flipped = move.flipped_indices
        added = {
            n for n in self.topology.neighbors[index]
            if n != -1 and not self.stones[n] and n not in self.frontier
        }
        # Flips preserve occupancy. Only the placement changes the frontier.
        self.frontier.remove(index)
        self.frontier.update(added)
        self.stones[index] = side
        for square in flipped:
            self.stones[square] = side
        try:
            line = self.negamax(other, depth - 1, -beta, -alpha)
        finally:
            self.stones[index] = Cell.EMPTY
            for square in flipped:
                self.stones[square] = other
            self.frontier.difference_update(added)
            self.frontier.add(index)
        return _Line(-line.utility, (move.coordinate, *line.pv), line.terminal, line.solved)

    def negamax(
        self, side: Color, depth: int, alpha: int, beta: int, moves: list[Move] | None = None
    ) -> _Line:
        self.check_stop()
        other = opponent(side)
        # Only cache branching subtrees. Leaves use the live buffer directly.
        key = (bytes(self.stones), side) if depth >= 2 else None
        entry = self.table.get(key) if key is not None else None
        if entry is not None and entry.depth == depth and (
            entry.bound == "exact"
            or (entry.bound == "lower" and entry.line.utility >= beta)
            or (entry.bound == "upper" and entry.line.utility <= alpha)
        ):
            return entry.line

        if moves is None:
            moves = self.moves(side)
        if not moves:
            other_moves = self.moves(other)
            if other_moves:
                line = self.negamax(other, depth, -beta, -alpha, other_moves)
                return _Line(-line.utility, line.pv, line.terminal, line.solved)
            difference = self.disc_difference(side, other)
            utility = -difference if self.victory is Victory.LEAST else difference
            return _Line(_terminal_value(utility), (), True, True)
        if depth == 0:
            mobility = len(moves) - len(self.moves(other))
            return _Line(self.evaluate(side, other, mobility), (), False, False)

        if entry is None:
            moves.sort(key=self.move_priority)
        else:
            moves.sort(key=lambda move: (move.coordinate != entry.line.pv[0], self.move_priority(move)))
        original_alpha = alpha
        best = _Line(-_INFINITY, (), False, True)
        solved = True
        for move in moves:
            line = self.play(move, side, other, depth, alpha, beta)
            if line.utility > best.utility:
                best = line
            # Every visited branch can affect the proof, including a TT bound.
            solved = solved and line.solved
            alpha = max(alpha, best.utility)
            if alpha >= beta:
                break

        best = _Line(best.utility, best.pv, best.terminal, solved)
        if key is not None and (entry is not None or len(self.table) < self.table_limit):
            bound = "exact"
            if best.utility <= original_alpha:
                bound = "upper"
            elif best.utility >= beta:
                bound = "lower"
            self.table[key] = _Entry(depth, best, bound)
        return best


def _root_candidate(
    line: _Line, depth: int, sign: int, victory: Victory, point_scoring: str,
) -> ExCandidate:
    if line.terminal:
        kind = "exact_disc_difference" if line.solved else "terminal_line_disc_difference"
        scoring_id = _DISC_SCORING
        score = _disc_difference(line.utility, victory)
    else:
        kind, scoring_id, score = "ex_points", point_scoring, line.utility
    return ExCandidate(
        line.pv[0], sign * score, line.pv, value_kind=kind, scoring_id=scoring_id, depth=depth,
        bound="exact" if line.solved or not line.terminal else None,
        completeness="exact" if line.solved else "estimated",
    )


def _iteration_result(
    lines: list[_Line], depth: int, solved: bool, position: Position, passed: Color | None,
    point_scoring: str, requested_scoring: str | None, candidate_range: CandidateRange,
    legal_count: int,
) -> EngineResult:
    sign = -1 if passed is not None else 1
    lines.sort(key=lambda line: -line.utility)
    candidates = tuple(_root_candidate(line, depth, sign, position.victory, point_scoring) for line in lines)
    best = candidates[0]
    kind, scoring, score, bound = best.value_kind, best.scoring_id, best.score, best.bound
    if kind == "exact_disc_difference" and not solved:
        kind, bound = "terminal_line_disc_difference", None
    status = "complete"
    completeness = "exact" if solved else "estimated"
    if requested_scoring == _DISC_SCORING and not solved:
        status = "incomplete"
        if kind == "ex_points":
            kind, scoring, score, bound, completeness = "uncomputed", _DISC_SCORING, None, None, "uncomputed"
    return EngineResult(
        candidates, kind, position.side_to_move, scoring, "search", status, depth,
        score=score, passed=passed, bound=bound, completeness=completeness, asset_id="builtin",
        candidate_range=candidate_range, legal_count=legal_count,
    )


def search_ex(
    position: Position,
    profile: EngineProfile,
    *,
    cancelled: Callable[[], bool] | None = None,
    retain_completed_on_cancel: bool = False,
    scoring_id: str | None = None,
    on_checkpoint: Callable[[float, EngineResult], None] | None = None,
    candidate_range: CandidateRange = CandidateRange.ALL_CANDIDATES,
) -> EngineResult:
    """Return comparable candidates from the last completed depth.

    Rank them for the player who can move, and express their scores from the
    original turn's perspective. The caller owns any seeded game selection.
    A timeout before that point returns one unscored legal fallback. An opt-in
    cooperative stop returns the last complete iteration with status partial.
    Without a checkpoint, cancellation returns an uncomputed result. Checkpoint
    timestamps use the monotonic clock and mark completion of all root moves.
    An actual-disc request retains the candidates of unresolved iterations
    without promoting an estimated best move to an exact root value.
    """
    if profile.engine_id is not EngineId.EX:
        raise ValueError("EX search requires an EX profile.")
    if profile.engine_version not in EX_ENGINE_VERSIONS:
        raise ValueError("Unknown EX engine version.")

    deadline = monotonic() + profile.budget_ms / 1000
    perspective = position.side_to_move
    legacy = profile.engine_version == "ex-v1"
    point_scoring = f"ex_pt_v{1 if legacy else 2}_{position.victory.value}"
    passed = None
    first = None
    completed: list[_Line] = []
    completed_depth = None
    last_checkpoint = None
    solved = False
    status = "complete"
    legal_count = None
    try:
        search = _Search(position, deadline, cancelled, legacy_evaluation=legacy)
        side, other = perspective, opponent(perspective)
        first = next(search.iter_moves(side, fallback=True), None)
        if first is None:
            first = next(search.iter_moves(other, fallback=True), None)
            if first is None:
                return EngineResult(
                    (), "terminal_disc_difference", perspective, _DISC_SCORING, "rules", "complete", 0,
                    score=search.disc_difference(side, other), bound="exact", completeness="exact",
                    candidate_range=candidate_range, legal_count=0, pv_complete=True,
                )
            passed = side
            side, other = other, side

        empties = position.stones.count(Cell.EMPTY) - position.topology.wall_mask.count(1)
        max_depth = empties if profile.level is None else min(profile.level, empties)
        moves = search.moves(side)
        legal_count = len(moves)
        if profile.difficulty_id is DifficultyId.VERY_HARD and profile.level == 8 and empties <= 10:
            max_depth = empties
        first = min(moves, key=search.move_priority)
        for depth in range(1, max_depth + 1):
            iteration = []
            alpha = -_INFINITY
            for move in moves:
                search.check_stop()
                line = search.play(move, side, other, depth, alpha, _INFINITY)
                iteration.append(line)
                if candidate_range is CandidateRange.BEST_MOVE:
                    alpha = max(alpha, line.utility)
            completed_at = monotonic()
            if completed_at >= deadline:
                raise _SearchStopped("timeout")
            completed, completed_depth = iteration, depth
            solved = all(line.solved for line in completed)
            if candidate_range is CandidateRange.BEST_MOVE:
                best_index = max(range(len(iteration)), key=lambda index: iteration[index].utility)
                completed = [iteration[best_index]]
                moves.insert(0, moves.pop(best_index))
            if on_checkpoint is not None:
                last_checkpoint = _iteration_result(
                    completed, depth, solved, position, passed, point_scoring, scoring_id, candidate_range, legal_count,
                )
                on_checkpoint(completed_at, last_checkpoint)
            search.check_cancelled()
            if solved:
                break
    except _SearchStopped as stop:
        status = stop.args[0]

    if status == "cancelled" and (not retain_completed_on_cancel or completed_depth is None):
        return EngineResult(
            (), "uncomputed", perspective, scoring_id or point_scoring, "search", status, None,
            passed=passed, completeness="uncomputed",
            candidate_range=candidate_range, legal_count=legal_count,
        )
    if completed_depth is None:
        return EngineResult(
            (Candidate(first.coordinate, 0),), "uncomputed", perspective, scoring_id or point_scoring,
            "fallback", status, None, passed=passed, completeness="uncomputed",
            candidate_range=candidate_range, legal_count=legal_count,
        )

    result = last_checkpoint or _iteration_result(
        completed, completed_depth, solved, position, passed, point_scoring, scoring_id, candidate_range, legal_count,
    )
    if status == "cancelled":
        return replace(result, status="partial")
    if status == "timeout" and result.status != "incomplete":
        return replace(result, status="timeout")
    return result
