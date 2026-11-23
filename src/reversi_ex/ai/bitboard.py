"""Search state for all supported geometries using arbitrary-length bitsets."""

from collections import OrderedDict
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import reduce
from operator import and_, lshift, or_, rshift
from threading import Lock

from ..domain.board import DIRECTIONS, BoardTopology, Cell, Color, Position

_AXES = ((0, 1), (2, 3), (4, 7), (5, 6))
_GEOMETRY_CACHE_LIMIT = 4


def bit_indices(bits: int) -> Iterator[int]:
    """Yield set square indices in row-major order."""
    while bits:
        bit = bits & -bits
        yield bit.bit_length() - 1
        bits ^= bit


@dataclass(frozen=True, slots=True)
class _Direction:
    shift: Callable[[int, int], int]
    # Each source mask requires a full playable path to the destination.
    steps: tuple[tuple[int, int], ...]

    def advance(self, bits: int) -> int:
        distance, sources = self.steps[0]
        return self.shift(bits & sources, distance)


@dataclass(frozen=True, slots=True)
class Geometry:
    width: int
    height: int
    playable: int
    anchors: int
    corners: int
    edges: int
    axis_edges: tuple[int, ...]
    adjacent: tuple[int, ...]
    components: tuple[int, ...]
    directions: tuple[_Direction, ...]

    def coordinates(self, index: int) -> tuple[int, int]:
        return index % self.width, index // self.width

    def shift(self, bits: int, direction_index: int) -> int:
        return self.directions[direction_index].advance(bits)

    def neighbors(self, bits: int) -> int:
        if not bits:
            return 0
        result = 0
        for direction in self.directions:
            result |= direction.advance(bits)
        return result

    def axis_support(self, stable_bits: int) -> tuple[int, ...]:
        """Squares supported by an edge or an adjacent stable stone on each axis."""
        directions = self.directions
        return tuple(
            edge | directions[forward].advance(stable_bits) | directions[backward].advance(stable_bits)
            for edge, (forward, backward) in zip(self.axis_edges, _AXES)
        )


def _components(
    topology: BoardTopology, check_stop: Callable[[], None],
) -> tuple[int, ...]:
    """Compute eight-connected floor components once per topology."""
    size = len(topology.wall_mask)
    unvisited = bytearray(1 - wall for wall in topology.wall_mask)
    components = []
    for start in range(size):
        if start % 64 == 0:
            check_stop()
        if not unvisited[start]:
            continue
        cells = bytearray((size + 7) // 8)
        unvisited[start] = 0
        pending = [start]
        visited_count = 0
        while pending:
            index = pending.pop()
            cells[index // 8] |= 1 << (index % 8)
            for neighbor in topology.neighbors[index]:
                if neighbor != -1 and unvisited[neighbor]:
                    pending.append(neighbor)
                    unvisited[neighbor] = 0
            visited_count += 1
            if visited_count % 64 == 0:
                check_stop()
        components.append(int.from_bytes(cells, "little"))
    return tuple(components)


def _build_geometry(
    topology: BoardTopology, check_stop: Callable[[], None],
) -> Geometry:
    width, height = topology.width, topology.height
    size = width * height
    playable = 0
    sources = [0] * len(DIRECTIONS)
    adjacency = []
    for index, neighbors in enumerate(topology.neighbors):
        if index % 64 == 0:
            check_stop()
        adjacent = 0
        if not topology.wall_mask[index]:
            bit = 1 << index
            playable |= bit
            for direction, neighbor in enumerate(neighbors):
                if neighbor != -1:
                    sources[direction] |= bit
                    adjacent |= 1 << neighbor
        adjacency.append(adjacent)

    directions = []
    for (dx, dy), source in zip(DIRECTIONS, sources):
        delta = dx + dy * width
        shift, reverse = (lshift, rshift) if delta > 0 else (rshift, lshift)
        distance = abs(delta)
        steps = [(distance, source)]
        while source:
            source &= reverse(source, distance)
            if source:
                distance *= 2
                steps.append((distance, source))
        directions.append(_Direction(shift, tuple(steps)))

    axis_edges = tuple(playable & ~(sources[a] & sources[b]) for a, b in _AXES)
    anchors = reduce(and_, axis_edges, playable)
    edges = axis_edges[0] | axis_edges[1]
    corners = (1 | (1 << (width - 1)) | (1 << (size - width)) | (1 << (size - 1))) & playable
    return Geometry(
        width, height, playable, anchors, corners, edges, axis_edges,
        tuple(adjacency), _components(topology, check_stop), tuple(directions),
    )


_GEOMETRIES: OrderedDict[tuple[int, int, bytes], Geometry] = OrderedDict()
_GEOMETRY_LOCK = Lock()


def _geometry_for(topology: BoardTopology, check_stop: Callable[[], None]) -> Geometry:
    check_stop()
    # Keep the wall data needed for equality without retaining the domain's
    # per-square neighbor tuples after building the search geometry.
    key = topology.width, topology.height, topology.wall_mask
    with _GEOMETRY_LOCK:
        geometry = _GEOMETRIES.get(key)
        if geometry is not None:
            _GEOMETRIES.move_to_end(key)
            return geometry
    geometry = _build_geometry(topology, check_stop)
    check_stop()
    with _GEOMETRY_LOCK:
        _GEOMETRIES[key] = geometry
        _GEOMETRIES.move_to_end(key)
        if len(_GEOMETRIES) > _GEOMETRY_CACHE_LIMIT:
            _GEOMETRIES.popitem(last=False)
    return geometry


type _Undo = tuple[int, int, int, int, int, int]


class BitBoard:
    """Mutable search state. The caller tracks the side to move and passes."""

    __slots__ = ("geometry", "black", "white", "black_count", "white_count", "empty", "frontier")

    def __init__(
        self, position: Position, *, check_stop: Callable[[], None] = lambda: None,
    ) -> None:
        self.geometry = _geometry_for(position.topology, check_stop)
        black = white = 0
        for index, stone in enumerate(position.stones):
            if index % 64 == 0:
                check_stop()
            if stone == Cell.BLACK:
                black |= 1 << index
            elif stone == Cell.WHITE:
                white |= 1 << index
        self.black, self.white = black, white
        self.black_count, self.white_count = black.bit_count(), white.bit_count()
        self.empty = self.geometry.playable ^ (black | white)
        self.frontier = self.geometry.neighbors(black | white) & self.empty
        check_stop()

    def discs(self, side: Color) -> tuple[int, int]:
        if side is Cell.BLACK:
            return self.black, self.white
        return self.white, self.black

    def key(self, side: Color) -> tuple[int, int, Color]:
        """Exact local search key. Topology and scoring are fixed by its caller."""
        return self.black, self.white, side

    def active_area(self, legal_both: int) -> int:
        """All cells in components where at least one side can currently play."""
        return reduce(or_, (component for component in self.geometry.components if component & legal_both), 0)

    def legal(self, side: Color) -> int:
        """All legal placement bits, growing contiguous opponent runs in parallel."""
        own, other = self.discs(side)
        if not (own and other and self.empty):
            return 0
        legal = 0
        for direction in self.geometry.directions:
            shift = direction.shift
            steps = direction.steps
            distance, sources = steps[0]
            span = shift(own & sources, distance) & other
            if not span:
                continue
            packed = other
            for stride, path in steps:
                expanded = span | (shift(span & path, stride) & packed)
                if expanded == span:
                    break
                span = expanded
                # Ends of twice as many consecutive opponent stones.
                packed &= shift(packed & path, stride)
            legal |= shift(span & sources, distance)
        return legal & self.empty

    def flips(self, side: Color, move_bit: int) -> int:
        """Capture mask for a single empty square, using one-bit directional rays."""
        if not (self.empty & move_bit):
            return 0
        own, other = self.discs(side)
        flipped = 0
        for direction in self.geometry.directions:
            shift = direction.shift
            distance, sources = direction.steps[0]
            cursor = shift(move_bit & sources, distance)
            if not cursor & other:
                continue
            line = cursor
            cursor = shift(cursor & sources, distance)
            while cursor & other:
                line |= cursor
                cursor = shift(cursor & sources, distance)
            if cursor & own:
                flipped |= line
        return flipped

    def make(self, side: Color, move_bit: int, flips: int) -> _Undo:
        """Apply a known legal move and return the previous state for unmake."""
        undo = self.black, self.white, self.black_count, self.white_count, self.empty, self.frontier
        count = flips.bit_count()
        taken = move_bit | flips
        if side is Cell.BLACK:
            self.black |= taken
            self.white ^= flips
            self.black_count += count + 1
            self.white_count -= count
        else:
            self.white |= taken
            self.black ^= flips
            self.white_count += count + 1
            self.black_count -= count
        self.empty ^= move_bit
        self.frontier = (self.frontier | self.geometry.adjacent[move_bit.bit_length() - 1]) & self.empty
        return undo

    def unmake(self, undo: _Undo) -> None:
        self.black, self.white, self.black_count, self.white_count, self.empty, self.frontier = undo
