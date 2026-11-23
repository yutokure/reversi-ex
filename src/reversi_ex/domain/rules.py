"""Legal moves, turn resolution and the actual-disc result."""

from collections.abc import Iterator, Sequence
from dataclasses import dataclass

from .board import DIRECTIONS, BoardTopology, Cell, Color, Coordinate, Position, Victory, opponent


@dataclass(frozen=True, slots=True)
class Capture:
    direction: Coordinate
    indices: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class Move:
    coordinate: Coordinate
    captures: tuple[Capture, ...]

    @property
    def flipped_indices(self) -> tuple[int, ...]:
        return tuple(index for capture in self.captures for index in capture.indices)


@dataclass(frozen=True, slots=True)
class DiscCounts:
    black: int
    white: int


@dataclass(frozen=True, slots=True)
class MatchResult:
    counts: DiscCounts
    victory: Victory
    winner: Color | None


@dataclass(frozen=True, slots=True)
class TurnResolution:
    position: Position
    passed: Color | None = None
    result: MatchResult | None = None


class IllegalMove(ValueError):
    """The square does not give a legal capture for the current color."""


def _move_at_index(
    topology: BoardTopology, stones: Sequence[int], index: int, color: Color, enemy: Color
) -> Move | None:
    if stones[index] != Cell.EMPTY or topology.wall_mask[index]:
        return None
    captures = []
    neighbors = topology.neighbors
    for direction_index, step in enumerate(neighbors[index]):
        if step == -1 or stones[step] != enemy:
            continue
        line = []
        while step != -1 and stones[step] == enemy:
            line.append(step)
            step = neighbors[step][direction_index]
        if step != -1 and stones[step] == color:
            captures.append(Capture(DIRECTIONS[direction_index], tuple(line)))
    if captures:
        return Move(topology.coordinates(index), tuple(captures))
    return None


def move_at(
    topology: BoardTopology, stones: Sequence[int], coordinate: Coordinate, color: Color
) -> Move | None:
    """Find directional captures using a valid stone buffer, including a search bytearray."""
    enemy = opponent(color)
    if not topology.contains(coordinate):
        return None
    return _move_at_index(topology, stones, topology.index_at(coordinate), color, enemy)


def iter_legal_moves(topology: BoardTopology, stones: Sequence[int], color: Color) -> Iterator[Move]:
    """Yield legal moves in row-major order using the same directional scan."""
    enemy = opponent(color)
    for index, stone in enumerate(stones):
        if stone == Cell.EMPTY:
            move = _move_at_index(topology, stones, index, color, enemy)
            if move is not None:
                yield move


def legal_moves(position: Position, color: Color | None = None) -> tuple[Move, ...]:
    side = position.side_to_move if color is None else color
    return tuple(iter_legal_moves(position.topology, position.stones, side))


def apply_move(position: Position, coordinate: Coordinate) -> tuple[Position, Move]:
    """Apply a legal move and hand the turn to the opponent for resolution."""
    color = position.side_to_move
    move = move_at(position.topology, position.stones, coordinate, color)
    if move is None:
        raise IllegalMove(f"Illegal move for {color.name}: {coordinate!r}")
    stones = bytearray(position.stones)
    stones[position.topology.index_at(move.coordinate)] = color
    for index in move.flipped_indices:
        stones[index] = color
    return Position(position.topology, bytes(stones), opponent(color), position.victory), move


def count_discs(position: Position) -> DiscCounts:
    return DiscCounts(position.stones.count(Cell.BLACK), position.stones.count(Cell.WHITE))


def resolve_turn(position: Position) -> TurnResolution:
    """Preserve a legal turn, auto-pass one side, or settle a terminal board."""
    color = position.side_to_move
    if next(iter_legal_moves(position.topology, position.stones, color), None) is not None:
        return TurnResolution(position)
    other = opponent(color)
    if next(iter_legal_moves(position.topology, position.stones, other), None) is not None:
        return TurnResolution(position.with_turn(other), passed=color)

    counts = count_discs(position)
    winner = None
    if counts.black != counts.white:
        black_wins = (counts.black > counts.white) == (position.victory is Victory.MOST)
        winner = Cell.BLACK if black_wins else Cell.WHITE
    return TurnResolution(position, result=MatchResult(counts, position.victory, winner))
