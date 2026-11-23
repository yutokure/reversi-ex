"""Budgeted EX search using the domain's legal moves and turn rules."""

from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic

from ..domain.board import Cell, Color, Coordinate, Position, Victory, opponent
from ..domain.rules import Move, iter_legal_moves, resolve_turn
from .profiles import EngineId, EngineProfile
from .result import Candidate, EngineResult

_WIN_VALUE = 8192
_INFINITY = 16384
_TABLE_LIMIT = 8192
_DISC_SCORING = "actual_discs"


def _terminal_value(utility: int) -> int:
    if utility:
        return utility + (_WIN_VALUE if utility > 0 else -_WIN_VALUE)
    return 0


def _disc_difference(value: int, victory: Victory) -> int:
    if value:
        value -= _WIN_VALUE if value > 0 else -_WIN_VALUE
    return -value if victory is Victory.LEAST else value


@dataclass(frozen=True, slots=True)
class _Entry:
    depth: int
    value: int
    pv: tuple[Coordinate, ...]
    bound: str


class _SearchStopped(Exception):
    pass


class _Search:
    def __init__(
        self, position: Position, deadline: float, cancelled: Callable[[], bool] | None
    ) -> None:
        self.topology = position.topology
        self.stones = bytearray(position.stones)
        self.victory = position.victory
        self.deadline = deadline
        self.cancelled = cancelled
        width, height = self.topology.width, self.topology.height
        self.corners = (0, width - 1, width * (height - 1), width * height - 1)
        # Geometry, rules and evaluation settings are fixed for this search.
        self.table: dict[tuple[bytes, Color], _Entry] = {}

    def check_stop(self) -> None:
        if self.cancelled is not None and self.cancelled():
            raise _SearchStopped("cancelled")
        if monotonic() >= self.deadline:
            raise _SearchStopped("timeout")

    def moves(self, side: Color) -> list[Move]:
        moves = []
        for move in iter_legal_moves(self.topology, self.stones, side):
            self.check_stop()
            moves.append(move)
        self.check_stop()
        return moves

    def disc_difference(self, side: Color, other: Color) -> int:
        return self.stones.count(side) - self.stones.count(other)

    def evaluate(self, side: Color, other: Color, mobility: int) -> int:
        discs = self.disc_difference(side, other)
        corners = sum(
            (self.stones[index] == side) - (self.stones[index] == other)
            for index in self.corners
        )
        if self.victory is Victory.LEAST:
            value = -2 * discs - 18 * corners + 3 * mobility
        else:
            value = discs + 24 * corners + 8 * mobility
        return max(-_WIN_VALUE + 1, min(_WIN_VALUE - 1, value))

    def play(
        self, move: Move, side: Color, other: Color, depth: int, alpha: int, beta: int
    ) -> tuple[int, tuple[Coordinate, ...]]:
        index = self.topology.index_at(move.coordinate)
        flipped = move.flipped_indices
        self.stones[index] = side
        for square in flipped:
            self.stones[square] = side
        try:
            value, pv = self.negamax(other, depth - 1, -beta, -alpha)
        finally:
            self.stones[index] = Cell.EMPTY
            for square in flipped:
                self.stones[square] = other
        return -value, (move.coordinate, *pv)

    def negamax(
        self, side: Color, depth: int, alpha: int, beta: int, moves: list[Move] | None = None
    ) -> tuple[int, tuple[Coordinate, ...]]:
        self.check_stop()
        other = opponent(side)
        # Only cache branching subtrees. Leaves use the live buffer directly.
        key = (bytes(self.stones), side) if depth >= 2 else None
        entry = self.table.get(key) if key is not None else None
        if entry is not None and entry.depth == depth and (
            entry.bound == "exact"
            or (entry.bound == "lower" and entry.value >= beta)
            or (entry.bound == "upper" and entry.value <= alpha)
        ):
            return entry.value, entry.pv

        if moves is None:
            moves = self.moves(side)
        if not moves:
            other_moves = self.moves(other)
            if other_moves:
                value, pv = self.negamax(other, depth, -beta, -alpha, other_moves)
                return -value, pv
            difference = self.disc_difference(side, other)
            utility = -difference if self.victory is Victory.LEAST else difference
            return _terminal_value(utility), ()
        if depth == 0:
            mobility = len(moves) - len(self.moves(other))
            return self.evaluate(side, other, mobility), ()

        if entry is not None:
            moves.sort(key=lambda move: move.coordinate != entry.pv[0])
        original_alpha = alpha
        best_value, best_pv = -_INFINITY, ()
        for move in moves:
            value, pv = self.play(move, side, other, depth, alpha, beta)
            if value > best_value:
                best_value, best_pv = value, pv
            alpha = max(alpha, best_value)
            if alpha >= beta:
                break

        if key is not None and (entry is not None or len(self.table) < _TABLE_LIMIT):
            bound = "exact"
            if best_value <= original_alpha:
                bound = "upper"
            elif best_value >= beta:
                bound = "lower"
            self.table[key] = _Entry(depth, best_value, best_pv, bound)
        return best_value, best_pv


def search_ex(
    position: Position,
    profile: EngineProfile,
    *,
    cancelled: Callable[[], bool] | None = None,
) -> EngineResult:
    """Return comparable candidates from the last completed depth.

    A timeout before that point returns one unscored legal fallback. Cancellation
    discards the candidates.
    """
    if profile.engine_id is not EngineId.EX:
        raise ValueError("EX search requires an EX profile.")

    deadline = monotonic() + profile.budget_ms / 1000
    perspective = position.side_to_move
    scoring_id = f"ex_pt_v1_{position.victory.value}"
    if cancelled is not None and cancelled():
        return EngineResult(
            (), "uncomputed", perspective, scoring_id, "search", "cancelled", None,
            completeness="uncomputed",
        )

    resolution = resolve_turn(position)
    if resolution.result is not None:
        counts = resolution.result.counts
        difference = counts.black - counts.white
        return EngineResult(
            (), "terminal_disc_difference", perspective, _DISC_SCORING, "rules", "complete", 0,
            score=difference if perspective is Cell.BLACK else -difference,
            bound="exact", completeness="exact",
        )

    side = resolution.position.side_to_move
    other = opponent(side)
    sign = 1 if side is perspective else -1
    passed = resolution.passed
    first = next(iter_legal_moves(position.topology, position.stones, side))
    search = _Search(position, deadline, cancelled)
    empties = position.stones.count(Cell.EMPTY) - position.topology.wall_mask.count(1)
    max_depth = empties if profile.level is None else min(profile.level, empties)
    completed: list[tuple[int, tuple[Coordinate, ...]]] = []
    completed_depth = None
    status = "complete"
    try:
        moves = search.moves(side)
        for depth in range(1, max_depth + 1):
            iteration = []
            for move in moves:
                search.check_stop()
                # A full root window gives every candidate a comparable score.
                iteration.append(search.play(move, side, other, depth, -_INFINITY, _INFINITY))
            search.check_stop()
            completed, completed_depth = iteration, depth
    except _SearchStopped as stop:
        status = stop.args[0]

    if status == "cancelled":
        return EngineResult(
            (), "uncomputed", perspective, scoring_id, "search", status, None,
            passed=passed, completeness="uncomputed",
        )
    if completed_depth is None:
        return EngineResult(
            (Candidate(first.coordinate, 0),), "uncomputed", perspective, scoring_id,
            "fallback", status, None, passed=passed, completeness="uncomputed",
        )

    completed.sort(key=lambda scored: -scored[0])
    if completed_depth == empties:
        candidates = tuple(
            Candidate(pv[0], sign * _disc_difference(value, position.victory), pv)
            for value, pv in completed
        )
        return EngineResult(
            candidates, "exact_disc_difference", perspective, _DISC_SCORING, "search",
            status, completed_depth, score=candidates[0].score, passed=passed,
            bound="exact", completeness="exact",
        )

    candidates = tuple(Candidate(pv[0], sign * value, pv) for value, pv in completed)
    return EngineResult(
        candidates, "ex_points", perspective, scoring_id, "search", status, completed_depth,
        score=candidates[0].score, passed=passed, bound="exact", completeness="estimated",
    )
