"""Board-only text interchange for the original EX format."""

from reversi_ex.domain import Cell, Color, Position, Victory

_SYMBOLS = {Cell.EMPTY: ".", Cell.BLACK: "B", Cell.WHITE: "W", Cell.WALL: "#"}
_ALIASES = {
    **dict.fromkeys(".0-_e", Cell.EMPTY),
    "b": Cell.BLACK,
    "w": Cell.WHITE,
    **dict.fromkeys("#x1s", Cell.WALL),
}


def parse_legacy_board(
    text: str, *, side_to_move: Color = Cell.BLACK, victory: Victory = Victory.MOST
) -> Position:
    """Parse EX text, using caller-provided defaults for absent metadata."""
    if not isinstance(text, str):
        raise ValueError("Board data must be text.")
    rows = []
    for line_number, line in enumerate(text.split("\n"), start=1):
        line = "".join(line.replace("\ufeff", "").split())
        if not line:
            continue
        row = []
        for symbol in line:
            cell = _ALIASES.get(symbol.lower())
            if cell is None:
                raise ValueError(f"Unsupported board symbol {symbol!r} on line {line_number}.")
            row.append(cell)
        rows.append(row)
    if not rows:
        raise ValueError("Board data is empty.")
    return Position.from_rows(rows, side_to_move=side_to_move, victory=victory)


def serialize_legacy_board(position: Position) -> str:
    """Write canonical .BW# rows with LF separators and no trailing newline."""
    topology = position.topology
    return "\n".join(
        "".join(_SYMBOLS[position.cell_at((x, y))] for x in range(topology.width))
        for y in range(topology.height)
    )
