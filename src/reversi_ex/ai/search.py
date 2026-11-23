"""Budgeted EX search using the domain's legal moves and turn rules."""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from time import monotonic

from ..domain.board import Cell, Color, Coordinate, Position, Victory, opponent
from ..domain.rules import Move, move_at
from .profiles import EX_ENGINE_VERSIONS, EngineId, EngineProfile
from .result import Candidate, EngineResult

_WIN_VALUE = 8192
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
        self.used_heuristic = False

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
        self.used_heuristic = True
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
        return max(-_WIN_VALUE + 1, min(_WIN_VALUE - 1, value))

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
    ) -> tuple[int, tuple[Coordinate, ...]]:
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
            value, pv = self.negamax(other, depth - 1, -beta, -alpha)
        finally:
            self.stones[index] = Cell.EMPTY
            for square in flipped:
                self.stones[square] = other
            self.frontier.difference_update(added)
            self.frontier.add(index)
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

        if entry is None:
            moves.sort(key=self.move_priority)
        else:
            moves.sort(key=lambda move: (move.coordinate != entry.pv[0], self.move_priority(move)))
        original_alpha = alpha
        best_value, best_pv = -_INFINITY, ()
        for move in moves:
            value, pv = self.play(move, side, other, depth, alpha, beta)
            if value > best_value:
                best_value, best_pv = value, pv
            alpha = max(alpha, best_value)
            if alpha >= beta:
                break

        if key is not None and (entry is not None or len(self.table) < self.table_limit):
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

    Rank them for the player who can move, and express their scores from the
    original turn's perspective. The caller owns any seeded game selection.
    A timeout before that point returns one unscored legal fallback. Cancellation
    discards the candidates.
    """
    if profile.engine_id is not EngineId.EX:
        raise ValueError("EX search requires an EX profile.")
    if profile.engine_version not in EX_ENGINE_VERSIONS:
        raise ValueError("Unknown EX engine version.")

    deadline = monotonic() + profile.budget_ms / 1000
    perspective = position.side_to_move
    legacy = profile.engine_version == "ex-v1"
    scoring_id = f"ex_pt_v{1 if legacy else 2}_{position.victory.value}"
    passed = None
    first = None
    completed: list[tuple[int, tuple[Coordinate, ...]]] = []
    completed_depth = None
    solved = False
    status = "complete"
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
                )
            passed = side
            side, other = other, side

        empties = position.stones.count(Cell.EMPTY) - position.topology.wall_mask.count(1)
        max_depth = empties if profile.level is None else min(profile.level, empties)
        moves = search.moves(side)
        first = min(moves, key=search.move_priority)
        for depth in range(1, max_depth + 1):
            search.used_heuristic = False
            iteration = []
            for move in moves:
                search.check_stop()
                # A full root window gives every candidate a comparable score.
                iteration.append(search.play(move, side, other, depth, -_INFINITY, _INFINITY))
            search.check_stop()
            completed, completed_depth = iteration, depth
            # The position can be solved with playable empties left when all
            # searched leaves are terminal. Same-depth TT hits are from this iteration.
            if not search.used_heuristic:
                solved = True
                break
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

    sign = -1 if passed is not None else 1
    completed.sort(key=lambda scored: -scored[0])
    if solved:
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
