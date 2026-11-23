"""Immutable board data shared by play, replay, editing and search."""

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from enum import IntEnum, StrEnum
from hashlib import blake2b
from typing import Literal

type Coordinate = tuple[int, int]


class Cell(IntEnum):
    EMPTY = 0
    BLACK = 1
    WHITE = 2
    WALL = 3


type Color = Literal[Cell.BLACK, Cell.WHITE]


class Victory(StrEnum):
    MOST = "most"
    LEAST = "least"


MIN_BOARD_SIDE = 4
MAX_BOARD_SIDE = 64
DIRECTIONS: tuple[Coordinate, ...] = (
    (1, 0), (-1, 0), (0, 1), (0, -1),
    (1, 1), (1, -1), (-1, 1), (-1, -1),
)


def opponent(color: Color) -> Color:
    if color is Cell.BLACK:
        return Cell.WHITE
    if color is Cell.WHITE:
        return Cell.BLACK
    raise ValueError("Color must be BLACK or WHITE.")


@dataclass(frozen=True, slots=True)
class BoardTopology:
    """Row-major wall mask (0 = playable, 1 = wall) and directional steps.

    Each neighbors entry follows DIRECTIONS. A step into a wall or off the
    board is -1, as are all steps from a wall.
    """

    width: int
    height: int
    wall_mask: bytes
    neighbors: tuple[tuple[int, ...], ...] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        for side in (self.width, self.height):
            if type(side) is not int or not MIN_BOARD_SIDE <= side <= MAX_BOARD_SIDE:
                raise ValueError("Each board side must be an integer between 4 and 64.")
        if (
            type(self.wall_mask) is not bytes
            or len(self.wall_mask) != self.width * self.height
            or any(value not in (0, 1) for value in self.wall_mask)
        ):
            raise ValueError("Wall mask must contain one 0 or 1 byte per square.")

        neighbors = []
        for index, is_wall in enumerate(self.wall_mask):
            x, y = index % self.width, index // self.width
            if is_wall:
                neighbors.append((-1,) * len(DIRECTIONS))
            else:
                neighbors.append(tuple(self._neighbor(x + dx, y + dy) for dx, dy in DIRECTIONS))
        object.__setattr__(self, "neighbors", tuple(neighbors))

    def _neighbor(self, x: int, y: int) -> int:
        if 0 <= x < self.width and 0 <= y < self.height:
            index = y * self.width + x
            if not self.wall_mask[index]:
                return index
        return -1

    def contains(self, coordinate: Coordinate) -> bool:
        if not isinstance(coordinate, tuple) or len(coordinate) != 2:
            return False
        x, y = coordinate
        return type(x) is int and type(y) is int and 0 <= x < self.width and 0 <= y < self.height

    def index_at(self, coordinate: Coordinate) -> int:
        if not self.contains(coordinate):
            raise ValueError(f"Square outside the board: {coordinate!r}")
        x, y = coordinate
        return y * self.width + x

    def coordinates(self, index: int) -> Coordinate:
        if type(index) is not int or not 0 <= index < len(self.wall_mask):
            raise ValueError(f"Index outside the board: {index!r}")
        return index % self.width, index // self.width


@dataclass(frozen=True, slots=True)
class Position:
    """A snapshot, with one row-major EMPTY, BLACK or WHITE byte per square."""

    topology: BoardTopology
    stones: bytes
    side_to_move: Color = Cell.BLACK
    victory: Victory = Victory.MOST

    def __post_init__(self) -> None:
        opponent(self.side_to_move)
        if not isinstance(self.victory, Victory):
            raise ValueError("Victory condition must be a Victory value.")
        if not isinstance(self.topology, BoardTopology):
            raise ValueError("A BoardTopology is required.")
        if type(self.stones) is not bytes or len(self.stones) != len(self.topology.wall_mask):
            raise ValueError("The stone buffer must have one byte per square.")
        if any(
            stone > Cell.WHITE or (stone != Cell.EMPTY and wall)
            for stone, wall in zip(self.stones, self.topology.wall_mask)
        ):
            raise ValueError("Invalid stone value or stone placed on a wall.")

    @classmethod
    def from_rows(
        cls,
        rows: Iterable[Iterable[Cell]],
        *,
        side_to_move: Color = Cell.BLACK,
        victory: Victory = Victory.MOST,
    ) -> "Position":
        grid = tuple(tuple(row) for row in rows)
        width = len(grid[0]) if grid else 0
        if any(len(row) != width for row in grid):
            raise ValueError("Board rows must have equal length.")
        cells = tuple(cell for row in grid for cell in row)
        if any(not isinstance(cell, Cell) for cell in cells):
            raise ValueError("Board rows must contain Cell values.")
        topology = BoardTopology(width, len(grid), bytes(cell is Cell.WALL for cell in cells))
        stones = bytes(Cell.EMPTY if cell is Cell.WALL else cell for cell in cells)
        return cls(topology, stones, side_to_move, victory)

    def cell_at(self, coordinate: Coordinate) -> Cell:
        index = self.topology.index_at(coordinate)
        return Cell.WALL if self.topology.wall_mask[index] else Cell(self.stones[index])

    def with_turn(self, color: Color) -> "Position":
        return self if color is self.side_to_move else replace(self, side_to_move=color)

    @property
    def position_hash(self) -> str:
        """A stable digest of dimensions, walls, stones, turn and victory."""
        digest = blake2b(digest_size=16, person=b"rex-position-v1")
        digest.update(bytes((self.topology.width, self.topology.height, self.side_to_move)))
        digest.update(self.victory.value.encode("ascii"))
        digest.update(self.topology.wall_mask)
        digest.update(self.stones)
        return digest.hexdigest()
