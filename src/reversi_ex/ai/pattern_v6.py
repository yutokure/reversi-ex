"""Experimental EX local-pattern evaluator with a terminal-utility target."""

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from itertools import chain
import json
from pathlib import Path
from types import MappingProxyType

from ..domain.board import BoardTopology, Cell, Color, Position, Victory, opponent
from .bitboard import BitBoard
from .evaluation import Evaluation, V4_FEATURE_NAMES, V4_FEATURE_SCALE

ASSET_SCHEMA = "exr-pattern-v1"
TARGET = "terminal-rule-margin/playable"
WEIGHT_SCALE = 65536
_CODE_BITS = 18
_PHASE_BITS = 2
_CODE_MASK = (1 << _CODE_BITS) - 1
_PHASE_FREE = 3

_PATCH = tuple((x, y) for y in (-1, 0, 1) for x in (-1, 0, 1))
_LINE_DIRECTIONS = ((1, 0), (0, 1), (1, 1), (1, -1))
_LINES = tuple(tuple((dx * i, dy * i) for i in range(-2, 3)) for dx, dy in _LINE_DIRECTIONS)
_SHAPES = ((_PATCH,), _LINES)


def _patch_transforms() -> tuple[tuple[int, ...], ...]:
    indices = {offset: i for i, offset in enumerate(_PATCH)}
    return tuple(
        tuple(indices[(sx * (y if transpose else x), sy * (x if transpose else y))] for x, y in _PATCH)
        for transpose in (False, True) for sx in (-1, 1) for sy in (-1, 1)
    )


_TRANSFORMS = (_patch_transforms(), (tuple(range(5)), tuple(reversed(range(5)))))


@lru_cache(maxsize=16_384)
def _canonicalize(kind: int, code: int) -> tuple[int, int]:
    """Return a geometry- and color-canonical code and its orientation sign."""
    permutations = _TRANSFORMS[kind]
    size = len(permutations[0])
    cells = tuple((code >> (2 * i)) & 3 for i in range(size))
    reversed_colors = tuple(2 if cell == 1 else 1 if cell == 2 else cell for cell in cells)
    original = min(sum(cells[j] << (2 * i) for i, j in enumerate(order)) for order in permutations)
    swapped = min(sum(reversed_colors[j] << (2 * i) for i, j in enumerate(order)) for order in permutations)
    return min(original, swapped), (original < swapped) - (original > swapped)


def pattern_kind(code: int) -> int:
    return code >> (_CODE_BITS + _PHASE_BITS)


def _key(kind: int, phase: int, code: int) -> int:
    return (kind << (_CODE_BITS + _PHASE_BITS)) | (phase << _CODE_BITS) | code


@dataclass(frozen=True, slots=True)
class _Window:
    kind: int
    cells: tuple[int, ...]
    playable: int


@dataclass(frozen=True, slots=True)
class PatternGeometry:
    windows: tuple[_Window, ...]
    touching: tuple[tuple[int, ...], ...]
    counts: tuple[int, int]


@lru_cache(maxsize=4)
def _geometry(width: int, height: int, walls: bytes) -> PatternGeometry:
    """Precompute all window indices and their inverse map for a fixed terrain."""
    size = width * height
    windows: list[_Window] = []
    touching: list[list[int]] = [[] for _ in walls]
    counts = [0, 0]
    for square, wall in enumerate(walls):
        if wall:
            continue
        x, y = square % width, square // width
        for kind, orientations in enumerate(_SHAPES):
            for pattern in orientations:
                cells = []
                for dx, dy in pattern:
                    px, py = x + dx, y + dy
                    cell = px + py * width if 0 <= px < width and 0 <= py < height else size
                    cells.append(cell if cell < size and not walls[cell] else size)
                playable = sum(cell != size for cell in cells)
                if playable < 2:
                    continue
                window_index = len(windows)
                windows.append(_Window(kind, tuple(cells), playable))
                counts[kind] += 1
                for cell in cells:
                    if cell != size:
                        touching[cell].append(window_index)
    return PatternGeometry(tuple(windows), tuple(map(tuple, touching)), (counts[0], counts[1]))


class PatternState:
    """Maintain signed motif frequencies, updating windows that touch changed discs."""

    def __init__(self, position: Position, kinds: frozenset[int] = frozenset(range(len(_SHAPES)))) -> None:
        topology = position.topology
        self._topology = topology
        self._geometry = _geometry(topology.width, topology.height, topology.wall_mask)
        self._kinds = kinds
        self._cells = bytearray(position.stones)
        self._cells.append(Cell.WALL)
        self._counts: Counter[int] = Counter()
        self._values = [(0, 0, 0)] * len(self._geometry.windows)
        # A window with only walls and empty cells is color-symmetric.
        occupied_windows = set(chain.from_iterable(
            self._geometry.touching[index] for index, stone in enumerate(position.stones) if stone
        ))
        for index in occupied_windows:
            window = self._geometry.windows[index]
            if window.kind in self._kinds:
                self._values[index] = value = self._encode(window)
                self._add(*value)

    @property
    def topology(self) -> BoardTopology:
        return self._topology

    def _encode(self, window: _Window) -> tuple[int, int, int]:
        raw = occupied = 0
        for digit, cell in enumerate(window.cells):
            value = self._cells[cell]
            raw |= value << (2 * digit)
            occupied += value == Cell.BLACK or value == Cell.WHITE
        phase = min(2, (3 * occupied) // window.playable)
        code, sign = _canonicalize(window.kind, raw)
        return _key(window.kind, phase, code), _key(window.kind, _PHASE_FREE, code), sign

    def _add(self, key: int, backoff: int, sign: int) -> None:
        if not sign:
            return
        for index in (key, backoff):
            if updated := self._counts[index] + sign:
                self._counts[index] = updated
            else:
                self._counts.pop(index, None)

    def apply(self, changes: Mapping[int, Cell]) -> None:
        """Apply row-major placements, flips, or removals as one update."""
        dirty = set()
        walls = self._topology.wall_mask
        for cell, value in changes.items():
            if (type(cell) is not int or not 0 <= cell < len(walls) or walls[cell]
                    or not isinstance(value, Cell) or value is Cell.WALL):
                raise ValueError("Invalid changed pattern cell.")
            if self._cells[cell] != value:
                dirty.update(self._geometry.touching[cell])
        for cell, value in changes.items():
            self._cells[cell] = value
        for index in dirty:
            window = self._geometry.windows[index]
            if window.kind not in self._kinds:
                continue
            key, backoff, sign = self._values[index]
            self._add(key, backoff, -sign)
            self._values[index] = value = self._encode(window)
            self._add(*value)

    def features(self, side: Color) -> dict[int, float]:
        """Represent each motif by its normalized signed frequency for this color."""
        opponent(side)  # Validate the viewpoint.
        sign = 1 if side is Cell.BLACK else -1
        return {key: sign * count / self._geometry.counts[pattern_kind(key)] for key, count in self._counts.items()}


def global_features(position: Position) -> tuple[float, ...]:
    """Whole-position v4 features used as the calibrated hybrid baseline."""
    board = BitBoard(position)
    side = position.side_to_move
    own, other = board.legal(side), board.legal(opponent(side))
    evaluation = Evaluation(board, position.victory, 4, own, other)
    return tuple(value / V4_FEATURE_SCALE for value in evaluation.feature_vector(side, own, other))


def feature_values(position: Position) -> dict[int, float]:
    """Global features use negative IDs, leaving nonnegative IDs to patterns."""
    features = PatternState(position).features(position.side_to_move)
    features.update((-i - 1, value) for i, value in enumerate(global_features(position)) if value)
    return features


def weighted_value(features: Mapping[int, float], weights: Mapping[int, int]) -> float:
    # Canonical key order keeps signed sums reproducible after make/unmake.
    value = sum(features[index] * weights[index] for index in sorted(features.keys() & weights.keys()))
    return max(-1.0, min(1.0, value / WEIGHT_SCALE))


def _valid_key(index: int, count: int) -> bool:
    if index < 0:
        return -count <= index
    kind = pattern_kind(index)
    return kind < len(_TRANSFORMS) and (index & _CODE_MASK) < 4 ** len(_TRANSFORMS[kind][0])


@dataclass(frozen=True, slots=True)
class PatternModel:
    """Validated rule-specific estimates in terminal-utility units."""

    asset_id: str
    weights: Mapping[Victory, Mapping[int, int]]

    @classmethod
    def load(cls, path: Path, *, expected_sha256: str | None = None) -> "PatternModel":
        data = path.read_bytes()
        digest = sha256(data).hexdigest()
        if expected_sha256 is not None and digest != expected_sha256:
            raise ValueError("Unexpected EX pattern asset SHA-256.")
        payload = json.loads(data)
        if (not isinstance(payload, dict) or payload.get("schema") != ASSET_SCHEMA
                or payload.get("target") != TARGET or payload.get("weight_scale") != WEIGHT_SCALE
                or not isinstance(payload.get("weights"), dict) or set(payload["weights"]) != set(Victory)):
            raise ValueError("Incompatible EX pattern asset.")
        heads = {}
        for rule in Victory:
            raw_head = payload["weights"][rule]
            if not isinstance(raw_head, dict):
                raise ValueError("Missing EX pattern rule weights.")
            head = {}
            for key, weight in raw_head.items():
                try:
                    index = int(key)
                except ValueError as exc:
                    raise ValueError("Invalid EX pattern key.") from exc
                if (str(index) != key or not _valid_key(index, len(V4_FEATURE_NAMES[rule]))
                        or type(weight) is not int or abs(weight) > 64 * WEIGHT_SCALE):
                    raise ValueError("Invalid EX pattern weight or key.")
                head[index] = weight
            heads[rule] = MappingProxyType(head)
        return cls(f"sha256:{digest}", MappingProxyType(heads))

    def predict(self, position: Position) -> float:
        """Estimate the original mover's signed terminal margin per playable square."""
        weights = self.weights[position.victory]
        kinds = frozenset(pattern_kind(key) for key in weights if key >= 0)
        features = PatternState(position, kinds).features(position.side_to_move) if kinds else {}
        if any(key < 0 for key in weights):
            features.update((-i - 1, value) for i, value in enumerate(global_features(position)) if value)
        return weighted_value(features, weights)
