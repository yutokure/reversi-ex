"""Board sizes, victory conditions and initial layouts for the six modes."""

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType

from .board import MAX_BOARD_SIDE, MIN_BOARD_SIDE, BoardTopology, Cell, Coordinate, Position, Victory


class Mode(StrEnum):
    NORMAL = "normal"
    CORNER_WALLS = "corner_walls"
    LEAST = "least"
    RIVER64 = "river64"
    SANDBOX = "sandbox"
    DUNGEON = "dungeon"


@dataclass(frozen=True, slots=True)
class ModeDefinition:
    min_size: Coordinate
    max_size: Coordinate
    default_size: Coordinate
    victory_conditions: tuple[Victory, ...]

    def validate_dimensions(self, width: int, height: int) -> None:
        for name, side, minimum, maximum in zip(
            ("Width", "Height"), (width, height), self.min_size, self.max_size
        ):
            if type(side) is not int or not minimum <= side <= maximum:
                raise ValueError(f"{name} must be an integer between {minimum} and {maximum}.")

    def select_victory(self, victory: Victory | None) -> Victory:
        if victory is None:
            return self.victory_conditions[0]
        if not isinstance(victory, Victory) or victory not in self.victory_conditions:
            raise ValueError("Victory condition is unavailable for this mode.")
        return victory


_BOTH = (Victory.MOST, Victory.LEAST)
MODE_DEFINITIONS = MappingProxyType({
    Mode.NORMAL: ModeDefinition((4, 4), (32, 32), (8, 8), _BOTH),
    Mode.CORNER_WALLS: ModeDefinition((6, 6), (32, 32), (8, 8), _BOTH),
    Mode.LEAST: ModeDefinition((6, 6), (32, 32), (8, 8), (Victory.LEAST,)),
    Mode.RIVER64: ModeDefinition((64, 32), (64, 32), (64, 32), (Victory.MOST,)),
    Mode.SANDBOX: ModeDefinition(
        (MIN_BOARD_SIDE, MIN_BOARD_SIDE), (MAX_BOARD_SIDE, MAX_BOARD_SIDE), (8, 8), _BOTH
    ),
    Mode.DUNGEON: ModeDefinition((8, 8), (40, 40), (16, 16), _BOTH),
})


def _center_opening(width: int, height: int) -> Coordinate:
    return width // 2 - 1, height // 2 - 1


def _opening_squares(top_left: Coordinate) -> tuple[Coordinate, ...]:
    x, y = top_left
    return (x, y), (x + 1, y), (x, y + 1), (x + 1, y + 1)


def _place_opening(topology: BoardTopology, top_left: Coordinate, victory: Victory) -> Position:
    stones = bytearray(len(topology.wall_mask))
    for square, color in zip(
        _opening_squares(top_left), (Cell.WHITE, Cell.BLACK, Cell.BLACK, Cell.WHITE)
    ):
        stones[topology.index_at(square)] = color
    return Position(topology, bytes(stones), victory=victory)


def initial_position(
    mode: Mode = Mode.NORMAL,
    width: int | None = None,
    height: int | None = None,
    *,
    victory: Victory | None = None,
) -> Position:
    """Build a basic mode preset with Black to move, or an empty sandbox draft."""
    mode = Mode(mode)
    definition = MODE_DEFINITIONS[mode]
    default_width, default_height = definition.default_size
    width = default_width if width is None else width
    height = default_height if height is None else height
    definition.validate_dimensions(width, height)
    victory = definition.select_victory(victory)

    if mode is Mode.DUNGEON:
        raise ValueError("Dungeon mode requires a generated floor mask and opening.")
    mask = bytearray(width * height)
    if mode is Mode.CORNER_WALLS:
        for index in (0, width - 1, (height - 1) * width, width * height - 1):
            mask[index] = 1
    elif mode is Mode.RIVER64:
        for row in range(height):
            if not 12 <= row <= 19:
                mask[row * width : (row + 1) * width] = b"\x01" * width

    topology = BoardTopology(width, height, bytes(mask))
    if mode is Mode.SANDBOX:
        return Position(topology, bytes(width * height), victory=victory)
    return _place_opening(topology, _center_opening(width, height), victory)


def assemble_dungeon_position(
    width: int,
    height: int,
    floor_mask: Iterable[Iterable[bool]],
    opening: Coordinate,
    *,
    wall_overrides: Iterable[Coordinate] = (),
    victory: Victory | None = None,
) -> Position:
    """Install a normalized worker floor mask and its already selected opening.

    True marks floor. The worker handles clipping, wall padding, empty-floor
    recovery and opening selection. It lists exactly the walls cleared by
    its center fallback.
    """
    definition = MODE_DEFINITIONS[Mode.DUNGEON]
    definition.validate_dimensions(width, height)
    victory = definition.select_victory(victory)
    rows = tuple(tuple(row) for row in floor_mask)
    if len(rows) != height or any(len(row) != width for row in rows):
        raise ValueError("The normalized dungeon mask must match the requested dimensions.")
    if any(type(floor) is not bool for row in rows for floor in row):
        raise ValueError("The dungeon floor mask must contain boolean values.")

    if not isinstance(opening, tuple) or len(opening) != 2:
        raise ValueError("Dungeon opening must be a coordinate pair.")
    x, y = opening
    if type(x) is not int or type(y) is not int or not (0 <= x < width - 1 and 0 <= y < height - 1):
        raise ValueError("The 2×2 dungeon opening must fit within the board.")
    required_overrides = {square for square in _opening_squares(opening) if not rows[square[1]][square[0]]}
    overrides = set(wall_overrides)
    if overrides != required_overrides or (overrides and opening != _center_opening(width, height)):
        raise ValueError("Dungeon wall overrides must match the center fallback's blocked opening squares.")

    mask = bytearray(not floor for row in rows for floor in row)
    for x, y in overrides:
        mask[y * width + x] = 0
    return _place_opening(BoardTopology(width, height, bytes(mask)), opening, victory)
