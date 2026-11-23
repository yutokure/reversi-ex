"""Versioned EX heuristics over the common search board."""

from collections.abc import Callable
from math import isqrt

from ..domain.board import DIRECTIONS, Cell, Color, Victory, opponent
from .bitboard import BitBoard, Geometry
from .profiles import EX_GEOMETRY_WEIGHTS
from .result import EX_POINT_LIMIT

WEIGHTS_ID = EX_GEOMETRY_WEIGHTS
_LATE_PHASE = 75


def stable_stones(
    geometry: Geometry, stones: int, check_stop: Callable[[], None] | None = None,
) -> int:
    """Prove same-color stability by growing the least fixed point.

    Each axis must have a direction immediately blocked by terrain or a
    previously proven same-color stone. Updates apply simultaneously, so two
    unproven neighbors cannot establish each other's stability.
    """
    stable = stones & geometry.anchors
    rounds = 0
    while stable:
        horizontal, vertical, diagonal, antidiagonal = geometry.axis_support(stable)
        supported = stones & horizontal & vertical & diagonal & antidiagonal
        if supported == stable:
            break
        stable = supported
        rounds += 1
        if check_stop is not None and rounds % 8 == 0:
            check_stop()
    return stable


def _normalized(difference: int, denominator: int, weight: int) -> int:
    value = abs(difference) * weight // denominator
    return -value if difference < 0 else value


def _min_flips(
    board: BitBoard, side: Color, moves: int, check_stop: Callable[[], None] | None,
) -> int:
    """The least a player must take if they choose any available move."""
    if not moves:
        return 0
    smallest = board.black_count + board.white_count
    checked = 0
    while moves and smallest > 1:
        move = moves & -moves
        moves ^= move
        smallest = min(smallest, board.flips(side, move).bit_count())
        checked += 1
        if check_stop is not None and checked % 32 == 0:
            check_stop()
    return smallest


class Evaluation:
    """Evaluation context for one search. Every leaf uses the same phase area."""

    __slots__ = (
        "board", "victory", "version", "scoring_id", "active", "capacity",
        "disc_capacity", "frozen_margin_black", "stable_capacity", "late_scale", "check_stop",
    )

    def __init__(
        self, board: BitBoard, victory: Victory, version: int,
        root_legal_black: int, root_legal_white: int,
        *, check_stop: Callable[[], None] | None = None,
    ) -> None:
        if version not in (1, 2, 3):
            raise ValueError("Unknown EX evaluation version.")
        self.board = board
        self.victory = victory
        self.version = version
        self.scoring_id = f"ex_pt_v{version}_{victory.value}"
        self.active = board.active_area(root_legal_black | root_legal_white)
        self.capacity = self.active.bit_count()
        frozen_black = (board.black & ~self.active).bit_count()
        frozen_white = (board.white & ~self.active).bit_count()
        self.disc_capacity = max(1, self.capacity + frozen_black + frozen_white)
        self.frozen_margin_black = _normalized(frozen_black - frozen_white, self.disc_capacity, 200)
        root_scale = isqrt(self.capacity)
        self.stable_capacity = 4 + root_scale
        self.late_scale = max(8, root_scale)
        self.check_stop = check_stop

    def score(self, side: Color, own_moves: int, other_moves: int) -> int:
        own, theirs = self.board.discs(side)
        discs = self.board.black_count - self.board.white_count
        if side is Cell.WHITE:
            discs = -discs
        own_mobility, other_mobility = own_moves.bit_count(), other_moves.bit_count()
        mobility = own_mobility - other_mobility
        if self.version == 3:
            empty = self.board.empty & self.active
            occupied = self.capacity - empty.bit_count()
            phase = 100 * occupied // max(1, self.capacity)
            value = self._geometry_score(
                side, own, theirs, discs, own_moves, other_moves, empty, phase,
                mobility, own_mobility + other_mobility,
            )
            if phase > _LATE_PHASE:
                # Late positions benefit from the older absolute mobility and
                # anchor terms. Their weight grows through the last quarter
                # of active placements without changing between siblings.
                late = phase - _LATE_PHASE
                compatible = self._compatible_score(own, theirs, discs, mobility)
                value = _normalized(
                    8 * self.late_scale * value + 32 * late * compatible,
                    self.late_scale * (8 + late),
                    1,
                )
        else:
            value = self._compatible_score(own, theirs, discs, mobility)
        return max(-EX_POINT_LIMIT, min(EX_POINT_LIMIT, value))

    def _compatible_score(self, own: int, theirs: int, discs: int, mobility: int) -> int:
        """Preserve the old scales and weights for fixed-depth comparisons."""
        board = self.board
        geometry = board.geometry
        if self.version == 1:
            corners = (own & geometry.corners).bit_count() - (theirs & geometry.corners).bit_count()
            if self.victory is Victory.LEAST:
                return -2 * discs - 18 * corners + 3 * mobility
            return discs + 24 * corners + 8 * mobility

        anchors = (own & geometry.anchors).bit_count() - (theirs & geometry.anchors).bit_count()
        exposure = risk = own_adjacent = other_adjacent = 0
        frontier = board.frontier
        occupied = board.black_count + board.white_count
        if self.version == 3:
            frontier &= self.active
            occupied = ((own | theirs) & self.active).bit_count()
        empty_anchors = geometry.anchors & frontier
        for direction in range(len(DIRECTIONS)):
            own_open = geometry.shift(own, direction) & frontier
            other_open = geometry.shift(theirs, direction) & frontier
            exposure += own_open.bit_count() - other_open.bit_count()
            if empty_anchors:
                risk += (own_open & empty_anchors).bit_count() - (other_open & empty_anchors).bit_count()
            own_adjacent |= own_open
            other_adjacent |= other_open
        active = max(1, occupied + 2 * frontier.bit_count())
        if self.victory is Victory.LEAST:
            return -(4 + 3 * occupied // active) * discs - 50 * anchors + exposure + 8 * mobility
        potential = other_adjacent.bit_count() - own_adjacent.bit_count()
        return (1 + 3 * occupied // active) * discs + 24 * anchors - exposure + potential + 8 * mobility - 2 * risk

    def _geometry_score(
        self, side: Color, own: int, theirs: int, discs: int,
        own_moves: int, other_moves: int, empty: int, phase: int, mobility: int, total_mobility: int,
    ) -> int:
        board = self.board
        geometry = board.geometry
        near_empty = geometry.neighbors(empty)
        own_exposed = (own & near_empty).bit_count()
        other_exposed = (theirs & near_empty).bit_count()
        exposed = own_exposed - other_exposed
        total_exposed = 4 + own_exposed + other_exposed
        # Frozen components have no impact on the live features. Their
        # existing discs still count towards the margin, from the opening on.
        frozen_margin = self.frozen_margin_black if side is Cell.BLACK else -self.frozen_margin_black
        own_stable = stable_stones(geometry, own & self.active, self.check_stop).bit_count()
        other_stable = stable_stones(geometry, theirs & self.active, self.check_stop).bit_count()
        stable = own_stable - other_stable
        stable_scale = self.stable_capacity + own_stable + other_stable

        if self.victory is Victory.LEAST:
            own_take = _min_flips(board, side, own_moves, self.check_stop)
            other_take = _min_flips(board, opponent(side), other_moves, self.check_stop)
            # Early on, exposed discs can be surrendered. Mobility gives more
            # ways to avoid a large capture, while a forced pass takes none.
            return (
                -_normalized(discs, self.disc_capacity, 220 + 6 * phase)
                - frozen_margin
                - _normalized(stable, stable_scale, 470 + 4 * phase)
                + _normalized(exposed, total_exposed, 350 - 2 * phase)
                + _normalized(mobility, 4 + total_mobility, 160 - phase)
                + _normalized(other_take - own_take, 2 + other_take + own_take, 360)
            )

        potential_own = geometry.neighbors(theirs) & empty
        potential_other = geometry.neighbors(own) & empty
        own_potential, other_potential = potential_own.bit_count(), potential_other.bit_count()
        anchor_moves = (own_moves & geometry.anchors).bit_count() - (other_moves & geometry.anchors).bit_count()
        empty_anchors = geometry.anchors & empty
        anchor_neighbors = geometry.neighbors(empty_anchors)
        anchor_risk = (own & anchor_neighbors).bit_count() - (theirs & anchor_neighbors).bit_count()
        edge_holes = geometry.edges & empty & potential_own & potential_other
        edge_access = (own_moves & edge_holes).bit_count() - (other_moves & edge_holes).bit_count()
        return (
            _normalized(discs, self.disc_capacity, 35 + 6 * phase * phase // 100)
            + frozen_margin
            + _normalized(stable, stable_scale, 300 + 6 * phase)
            - _normalized(exposed, total_exposed, 460 - 3 * phase)
            + _normalized(own_potential - other_potential, 4 + own_potential + other_potential, 150)
            + _normalized(mobility, 4 + total_mobility, 580 - 3 * phase)
            + _normalized(anchor_moves, 2 + empty_anchors.bit_count(), 390)
            - _normalized(anchor_risk, 2 + anchor_neighbors.bit_count(), 330 - 2 * phase)
            + _normalized(edge_access, 4 + edge_holes.bit_count(), 120)
        )
