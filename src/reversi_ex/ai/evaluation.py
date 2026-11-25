"""Versioned EX heuristics over the common search board."""

from collections.abc import Callable
from functools import cache
from hashlib import sha256
import json
from math import isqrt

from ..domain.board import DIRECTIONS, Cell, Color, Victory, opponent
from .bitboard import BitBoard, Geometry
from .profiles import EX_GEOMETRY_WEIGHTS
from .result import EX_POINT_LIMIT

WEIGHTS_ID = EX_GEOMETRY_WEIGHTS
V4_WEIGHTS_ID = "ex-v4-geometry-1"
V4_FEATURE_SCALE = 256
_LATE_PHASE = 75

V4_FEATURE_NAMES = {
    Victory.MOST: (
        "live_margin", "fixed_margin", "mobility", "quiet_access", "frontier",
        "stable", "anchor_access", "anchor_side_risk", "anchor_diagonal_risk", "edge_access",
    ),
    Victory.LEAST: (
        "live_margin", "fixed_margin", "mobility", "frontier", "stable", "forced_take",
        "capture_choice", "pass_pressure",
    ),
}
V4_COEFFICIENTS = {
    Victory.MOST: (470, 1150, 680, 140, -430, 820, 410, -160, -310, 130),
    Victory.LEAST: (-980, -1100, 180, 275, 0, 520, 140, 90),
}


@cache
def _learned_v4() -> tuple[str, dict[Victory, dict[str, tuple[int, ...]]]]:
    """Open and validate the opt-in asset once in each worker."""
    try:
        from ._learned_v4 import PAYLOAD, SHA256
    except (ImportError, SyntaxError) as exc:
        raise ValueError("The learned EX evaluation asset could not be loaded.") from exc
    if type(PAYLOAD) is not bytes or type(SHA256) is not str:
        raise ValueError("The learned EX evaluation asset has an invalid format.")
    digest = sha256(PAYLOAD).hexdigest()
    if digest != SHA256:
        raise ValueError("The learned EX v4 evaluation asset failed its SHA-256 check.")
    asset = json.loads(PAYLOAD)
    schema = {rule.value: list(features) for rule, features in V4_FEATURE_NAMES.items()}
    if (not isinstance(asset, dict) or asset.get("version") != 5 or asset.get("feature_schema") != schema
            or not isinstance(asset.get("weights"), dict)):
        raise ValueError("The learned EX v4 evaluation asset has an incompatible feature schema.")
    weights = {}
    valid_keys = {"all", "0", "1", "2", "0:open", "1:open", "2:open", "0:walls", "1:walls", "2:walls"}
    for rule in Victory:
        scopes = asset["weights"].get(rule.value)
        if not isinstance(scopes, dict) or "all" not in scopes or set(scopes) - valid_keys or any(
            not isinstance(row, list) or len(row) != len(schema[rule.value])
            or any(type(weight) is not int or abs(weight) > 8192 for weight in row)
            for row in scopes.values()
        ):
            raise ValueError(f"The learned EX v4 evaluation asset has invalid weights for {rule}.")
        weights[rule] = {scope: tuple(row) for scope, row in scopes.items()}
    return f"sha256:{digest}", weights


def verified_learned_asset() -> str:
    """Return the ID for the validated learned evaluation bundled with EX."""
    return _learned_v4()[0]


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


def _relative(own: int, other: int, smoothing: int) -> int:
    return _normalized(own - other, smoothing + own + other, V4_FEATURE_SCALE)


def _capture_options(
    board: BitBoard, side: Color, moves: int, check_stop: Callable[[], None] | None,
) -> tuple[int, int]:
    """Minimum capture and the breadth of capture sizes when choices are scarce."""
    if moves.bit_count() > 4:
        return _min_flips(board, side, moves, check_stop), 0
    if not moves:
        return 0, 0
    lower, upper = board.black_count + board.white_count, 0
    while moves:
        move = moves & -moves
        moves ^= move
        count = board.flips(side, move).bit_count()
        lower, upper = min(lower, count), max(upper, count)
    return lower, upper - lower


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
        "_components", "_fixed_margin_black", "_material_scale", "_asset_id", "_learned_weights", "_terrain",
    )

    def __init__(
        self, board: BitBoard, victory: Victory, version: int,
        root_legal_black: int, root_legal_white: int,
        *, check_stop: Callable[[], None] | None = None,
    ) -> None:
        if version not in (1, 2, 3, 4, 5):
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
        if version >= 4:
            self._components = tuple(
                (component, component.bit_count()) for component in board.geometry.components
                if component & self.active
            )
            self._fixed_margin_black = frozen_black - frozen_white
            self._material_scale = 8 * isqrt(self.disc_capacity)
        if version == 5:
            self._asset_id, weights = _learned_v4()
            self._learned_weights = weights[victory]
            geometry = board.geometry
            self._terrain = "open" if geometry.playable.bit_count() == geometry.width * geometry.height else "walls"

    @property
    def asset_id(self) -> str:
        if self.version == 5:
            return self._asset_id
        if self.version == 4:
            return V4_WEIGHTS_ID
        return WEIGHTS_ID if self.version == 3 else "builtin"

    def score(self, side: Color, own_moves: int, other_moves: int) -> int:
        if self.version >= 4:
            weights = V4_COEFFICIENTS[self.victory]
            if self.version == 5:
                phase = str(min(2, 3 * (self.capacity - (self.active & self.board.empty).bit_count())
                                // max(1, self.capacity)))
                scopes = self._learned_weights
                weights = scopes.get(f"{phase}:{self._terrain}", scopes.get(phase, scopes["all"]))
            stability = self.victory is Victory.MOST or bool(weights[4])
            features = self._v4_features(side, own_moves, other_moves, include_stability=stability)
            weighted = sum(weight * feature for weight, feature in zip(weights, features))
            value = _normalized(weighted, V4_FEATURE_SCALE, 1)
            return max(-EX_POINT_LIMIT, min(EX_POINT_LIMIT, value))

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

    def _regional_material(self, own: int, other: int, both_moves: int) -> tuple[int, int, int, int]:
        """Count each disc either as live or committed to the terminal margin."""
        board = self.board
        active = weighted_margin = closed_margin = phase_by_moves = 0
        for region, capacity in self._components:
            margin = (own & region).bit_count() - (other & region).bit_count()
            legal_count = (region & both_moves).bit_count()
            if not legal_count:
                closed_margin += margin
                continue
            active |= region
            occupied = capacity - (region & board.empty).bit_count()
            # Concentrated action on a large floor advances independently of
            # the unoccupied area. The whole-region phase still dominates.
            engaged = occupied + 2 * (region & board.frontier).bit_count()
            phase = (3 * (100 * occupied // capacity) + 100 * occupied // engaged) // 4
            weighted_margin += margin * (10 + 90 * phase * phase // 10_000)
            phase_by_moves += phase * legal_count
        tactical_weight = min(100, 3 * (100 - phase_by_moves // max(1, both_moves.bit_count())))
        return active, weighted_margin, closed_margin, tactical_weight

    def feature_vector(self, side: Color, own_moves: int, other_moves: int) -> tuple[int, ...]:
        """Return signed v4 features in rule-specific, stable column order."""
        if self.version < 4:
            raise ValueError("Feature vectors require EX evaluation v4.")
        return self._v4_features(side, own_moves, other_moves, include_stability=True)

    def _v4_features(
        self, side: Color, own_moves: int, other_moves: int, *, include_stability: bool,
    ) -> tuple[int, ...]:
        board, victory = self.board, self.victory
        geometry = board.geometry
        own, other = board.discs(side)
        active, weighted_margin, closed_margin, tactical_weight = self._regional_material(
            own, other, own_moves | other_moves,
        )
        fixed = self._fixed_margin_black if side is Cell.BLACK else -self._fixed_margin_black
        # A disc still matters in dense, large-board endgames. Scale with the
        # linear board dimension, then compress margins already far ahead.
        material_scale = self._material_scale
        live_margin = _normalized(weighted_margin, 100 * material_scale + abs(weighted_margin), V4_FEATURE_SCALE)
        fixed += closed_margin
        fixed_margin = _normalized(fixed, material_scale + abs(fixed), V4_FEATURE_SCALE)
        empty = board.empty & active
        exposed = geometry.neighbors(empty & board.frontier)
        stable = 0
        if include_stability:
            stable_own = stable_stones(geometry, own & active, self.check_stop).bit_count()
            stable_other = stable_stones(geometry, other & active, self.check_stop).bit_count()
            stable = _relative(stable_own, stable_other, self.stable_capacity)
        mobility = _relative(own_moves.bit_count(), other_moves.bit_count(), 4)

        if victory is Victory.LEAST:
            own_take, own_choice = _capture_options(board, side, own_moves, self.check_stop)
            other_take, other_choice = _capture_options(board, opponent(side), other_moves, self.check_stop)
            frontier = _relative((own & exposed).bit_count(), (other & exposed).bit_count(), 4)
            forcing = _relative(other_take, own_take, 2)
            flexibility = _relative(own_choice, other_choice, 3)
            pass_pressure = V4_FEATURE_SCALE * (bool(other_moves) - bool(own_moves))
            tactical = mobility, frontier, stable, forcing, flexibility, pass_pressure
            return (live_margin, fixed_margin, *(_normalized(value, 100, tactical_weight) for value in tactical))

        potential_own = geometry.neighbors(other) & empty
        potential_other = geometry.neighbors(own) & empty
        quiet_access = _relative(
            (potential_own & ~own_moves).bit_count(), (potential_other & ~other_moves).bit_count(), 6,
        )
        # Side-adjacent and diagonal support can give up an unclaimed anchor.
        # The general frontier feature excludes those discs so they have their
        # own cost, which disappears once the anchor is occupied.
        open_anchors = geometry.anchors & empty
        side_risk = diagonal_risk = 0
        if open_anchors:
            for direction in range(4):
                side_risk |= geometry.shift(open_anchors, direction)
                diagonal_risk |= geometry.shift(open_anchors, direction + 4)
        side_risk &= ~diagonal_risk
        exposed &= ~(side_risk | diagonal_risk)
        frontier = _relative((own & exposed).bit_count(), (other & exposed).bit_count(), 4)
        anchor_access = _relative((own_moves & open_anchors).bit_count(), (other_moves & open_anchors).bit_count(), 2)
        side_margin = _relative((own & side_risk).bit_count(), (other & side_risk).bit_count(), 2)
        diagonal_margin = _relative((own & diagonal_risk).bit_count(), (other & diagonal_risk).bit_count(), 2)
        edge_holes = geometry.edges & potential_own & potential_other & ~open_anchors
        edge_access = _relative((own_moves & edge_holes).bit_count(), (other_moves & edge_holes).bit_count(), 4)
        tactical = mobility, quiet_access, frontier, stable, anchor_access, side_margin, diagonal_margin, edge_access
        return (live_margin, fixed_margin, *(_normalized(value, 100, tactical_weight) for value in tactical))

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
