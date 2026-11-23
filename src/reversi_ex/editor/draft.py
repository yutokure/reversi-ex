"""Keep the editable draft and its history independent of trial matches."""

from collections.abc import Iterator
from dataclasses import dataclass, replace
from enum import StrEnum

from reversi_ex.application.match import MatchStateError
from reversi_ex.domain import (
    MODE_DEFINITIONS, BoardTopology, Cell, Color, Coordinate, Mode, Position, Victory,
    initial_position, opponent, resolve_turn,
)


@dataclass(frozen=True, slots=True)
class GenerationSource:
    generator_id: str
    version: str
    seed: int

    def __post_init__(self) -> None:
        if any(not isinstance(value, str) or not value.strip() for value in (self.generator_id, self.version)):
            raise ValueError("The generator ID and version are required.")
        if type(self.seed) is not int:
            raise ValueError("The generator seed must be an integer.")


@dataclass(frozen=True, slots=True)
class DraftState:
    position: Position
    player_color: Color = Cell.BLACK
    starting_color: Color | None = None
    generation: GenerationSource | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.position, Position):
            raise ValueError("A board position is required.")
        opponent(self.player_color)
        if self.starting_color is not None:
            opponent(self.starting_color)
        if self.generation is not None and not isinstance(self.generation, GenerationSource):
            raise ValueError("Invalid board generation source.")


@dataclass(frozen=True, slots=True)
class TrialStart:
    position: Position
    player_color: Color

    @property
    def starting_color(self) -> Color:
        return self.position.side_to_move


class PaintMode(StrEnum):
    BRUSH = "brush"
    LINE = "line"
    RECTANGLE = "rectangle"
    FILL = "fill"


def _line(start: Coordinate, end: Coordinate) -> Iterator[Coordinate]:
    x, y = start
    end_x, end_y = end
    dx, dy = abs(end_x - x), -abs(end_y - y)
    step_x = 1 if x < end_x else -1
    step_y = 1 if y < end_y else -1
    error = dx + dy
    while True:
        yield x, y
        if (x, y) == end:
            return
        doubled = 2 * error
        if doubled >= dy:
            error += dy
            x += step_x
        if doubled <= dx:
            error += dx
            y += step_y


def _rectangle(start: Coordinate, end: Coordinate) -> Iterator[Coordinate]:
    left, right = sorted((start[0], end[0]))
    top, bottom = sorted((start[1], end[1]))
    for x in range(left, right + 1):
        yield x, top
        yield x, bottom
    for y in range(top + 1, bottom):
        yield left, y
        yield right, y


def _region(cells: bytes, topology: BoardTopology, start: Coordinate) -> Iterator[Coordinate]:
    target = cells[topology.index_at(start)]
    pending = [start]
    seen = {start}
    while pending:
        x, y = pending.pop()
        yield x, y
        for square in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
            if square not in seen and topology.contains(square) and cells[topology.index_at(square)] == target:
                seen.add(square)
                pending.append(square)


def _cells(position: Position) -> bytes:
    return bytes(Cell.WALL if wall else stone for wall, stone in zip(position.topology.wall_mask, position.stones))


def _with_cells(position: Position, width: int, height: int, cells: bytes | bytearray) -> Position:
    walls = bytes(cell == Cell.WALL for cell in cells)
    topology = position.topology
    if (width, height, walls) != (topology.width, topology.height, topology.wall_mask):
        topology = BoardTopology(width, height, walls)
    stones = bytes(Cell.EMPTY if cell == Cell.WALL else cell for cell in cells)
    return replace(position, topology=topology, stones=stones)


@dataclass(slots=True)
class _Stroke:
    original: bytes
    cells: bytearray
    origin: Coordinate
    last: Coordinate | None
    paint: Cell
    mode: PaintMode
    mirror_x: bool
    mirror_y: bool

    def update(self, topology: BoardTopology, end: Coordinate) -> None:
        if self.mode is PaintMode.BRUSH:
            points = _line(self.last or end, end)
        elif self.mode is PaintMode.FILL:
            points = _region(self.original, topology, self.origin)
        else:
            self.cells[:] = self.original
            shape = _line if self.mode is PaintMode.LINE else _rectangle
            points = shape(self.origin, end)
        for x, y in points:
            columns = (x, topology.width - x - 1) if self.mirror_x else (x,)
            rows = (y, topology.height - y - 1) if self.mirror_y else (y,)
            for row in rows:
                for col in columns:
                    self.cells[row * topology.width + col] = self.paint
        self.last = end


class BoardDraft:
    """Own the undoable draft and one immutable snapshot during a trial."""

    def __init__(self, position: Position | None = None, *, player_color: Color = Cell.BLACK,
                 starting_color: Color | None = None, generation: GenerationSource | None = None) -> None:
        self._state = DraftState(position if position is not None else initial_position(Mode.SANDBOX),
                                 player_color, starting_color, generation)
        self._saved = self._state
        self._undo: list[DraftState] = []
        self._redo: list[DraftState] = []
        self._trial_snapshot: DraftState | None = None
        self._stroke: _Stroke | None = None

    @property
    def state(self) -> DraftState:
        return self._state

    @property
    def position(self) -> Position:
        return self.state.position

    @property
    def dirty(self) -> bool:
        return self.state != self._saved

    @property
    def in_trial(self) -> bool:
        return self._trial_snapshot is not None

    @property
    def painting(self) -> bool:
        return self._stroke is not None

    @property
    def can_undo(self) -> bool:
        return bool(self._undo) and not self.in_trial

    @property
    def can_redo(self) -> bool:
        return bool(self._redo) and not self.in_trial

    def _require_editing(self) -> None:
        if self.in_trial:
            raise MatchStateError("Return to the editor before changing the draft.")
        if self.painting:
            raise ValueError("Finish or cancel the current stroke first.")

    def _change(self, state: DraftState) -> bool:
        self._require_editing()
        if self.state == state:
            return False
        self._undo.append(self.state)
        self._state = state
        self._redo.clear()
        return True

    def undo(self) -> bool:
        self._require_editing()
        if not self.can_undo:
            return False
        self._redo.append(self.state)
        self._state = self._undo.pop()
        return True

    def redo(self) -> bool:
        self._require_editing()
        if not self.can_redo:
            return False
        self._undo.append(self.state)
        self._state = self._redo.pop()
        return True

    def mark_saved(self) -> None:
        self._require_editing()
        self._saved = self.state

    def load(self, state: DraftState) -> None:
        if not isinstance(state, DraftState):
            raise ValueError("A saved draft is required.")
        self._change(state)
        self.mark_saved()

    def import_position(self, position: Position) -> bool:
        return self._change(DraftState(position, self.state.player_color))

    def set_player_color(self, color: Color) -> bool:
        return self._change(replace(self.state, player_color=color))

    def set_starting_color(self, color: Color | None) -> bool:
        return self._change(replace(self.state, starting_color=color))

    def set_victory(self, victory: Victory) -> bool:
        return self._change(replace(self.state, position=replace(self.position, victory=victory)))

    def resize(self, width: int, height: int) -> bool:
        self._require_editing()
        MODE_DEFINITIONS[Mode.SANDBOX].validate_dimensions(width, height)
        topology = self.position.topology
        if (width, height) == (topology.width, topology.height):
            return False
        rows = _cells(self.position)
        cells = bytearray(width * height)
        copied_width = min(width, topology.width)
        for y in range(min(height, topology.height)):
            start = y * topology.width
            cells[y * width:y * width + copied_width] = rows[start:start + copied_width]
        return self._change(replace(self.state, position=_with_cells(self.position, width, height, cells)))

    def stamp_opening(self) -> bool:
        self._require_editing()
        topology = self.position.topology
        cells = bytearray(_cells(self.position))
        opening = initial_position(Mode.NORMAL, 4, 4)
        for index, stone in enumerate(opening.stones):
            if stone:
                x, y = opening.topology.coordinates(index)
                square = x + topology.width // 2 - 2, y + topology.height // 2 - 2
                cells[topology.index_at(square)] = stone
        return self._change(replace(self.state, position=_with_cells(
            self.position, topology.width, topology.height, cells,
        )))

    def cell_at(self, square: Coordinate) -> Cell:
        if stroke := self._stroke:
            return Cell(stroke.cells[self.position.topology.index_at(square)])
        return self.position.cell_at(square)

    def begin_stroke(self, square: Coordinate, paint: Cell, mode: PaintMode = PaintMode.BRUSH, *,
                     mirror_x: bool = False, mirror_y: bool = False) -> None:
        self._require_editing()
        topology = self.position.topology
        topology.index_at(square)
        if not isinstance(paint, Cell) or not isinstance(mode, PaintMode):
            raise ValueError("A paint cell and mode are required.")
        cells = _cells(self.position)
        stroke = _Stroke(cells, bytearray(cells), square, None, paint, mode, mirror_x, mirror_y)
        if mode is not PaintMode.FILL or cells[topology.index_at(square)] != paint:
            stroke.update(topology, square)
        self._stroke = stroke

    def extend_stroke(self, square: Coordinate | None) -> None:
        if (stroke := self._stroke) is None or stroke.mode is PaintMode.FILL:
            return
        if square is None:
            if stroke.mode is PaintMode.BRUSH:
                stroke.last = None
        elif square != stroke.last:
            topology = self.position.topology
            topology.index_at(square)
            stroke.update(topology, square)

    def finish_stroke(self) -> bool:
        stroke, self._stroke = self._stroke, None
        if stroke is None or stroke.cells == stroke.original:
            return False
        topology = self.position.topology
        return self._change(replace(self.state, position=_with_cells(
            self.position, topology.width, topology.height, stroke.cells,
        )))

    def cancel_stroke(self) -> None:
        self._stroke = None

    def begin_trial(self) -> TrialStart:
        """Freeze the draft after validation, leaving opening passes to the match."""
        self._require_editing()
        color = self.state.starting_color or self.state.player_color
        position = self.position.with_turn(color)
        if resolve_turn(position).result is not None:
            raise MatchStateError("Neither color can move. Place both colors and leave room to bracket a disc.")
        self._trial_snapshot = self.state
        return TrialStart(position, self.state.player_color)

    def return_to_draft(self) -> None:
        """Restore the original unsaved draft and its existing undo history."""
        if self._trial_snapshot is not None:
            self._state, self._trial_snapshot = self._trial_snapshot, None

    def edit_displayed(self, position: Position, *, generation: GenerationSource | None = None) -> bool:
        """Replace the draft with the caller's displayed position as one undo step."""
        if generation is None and self.in_trial:
            generation = self.state.generation
        state = DraftState(position, self.state.player_color, position.side_to_move, generation)
        self.return_to_draft()
        return self._change(state)
