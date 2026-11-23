"""Read standard coordinate transcripts and Egaroucid-style board strings."""

import re

from reversi_ex.application.match import MatchSession, TurnPassed
from reversi_ex.domain import BoardTopology, Cell, Coordinate, Position, Victory, initial_position

from .document import StudyDocument

_STANDARD = BoardTopology(8, 8, bytes(64))
_OPENING = initial_position()
_EXTERNAL_CELLS = {
    **dict.fromkeys("bBxX0*", Cell.BLACK),
    **dict.fromkeys("wWoO1", Cell.WHITE),
    **dict.fromkeys("-.", Cell.EMPTY),
}


def is_standard_position(position: Position) -> bool:
    return position.topology == _STANDARD and position.victory is Victory.MOST


def parse_standard_position(text: str) -> Position:
    board = "".join(text.split())
    if len(board) != 65:
        raise ValueError("A standard position needs 64 squares and one turn character.")
    try:
        stones = bytes(_EXTERNAL_CELLS[char] for char in board[:64])
        turn = _EXTERNAL_CELLS[board[64]]
    except KeyError as exc:
        raise ValueError(f"Invalid standard position character: {exc.args[0]!r}.") from exc
    if turn is Cell.EMPTY:
        raise ValueError("The last character must identify Black or White to move.")
    return Position(_STANDARD, stones, turn)


def format_standard_position(position: Position) -> str:
    if not is_standard_position(position):
        raise ValueError("Standard position export requires an 8×8 most-discs board without walls.")
    return "".join(".BW"[stone] for stone in position.stones) + " " + ".BW"[position.side_to_move]


def _standard_square(move: Coordinate) -> str:
    x, y = move
    return f"{chr(ord('a') + x)}{y + 1}"


def parse_standard_transcript(text: str, *, name: str = "研究") -> StudyDocument:
    """Validate every move before returning a new, independent study."""
    transcript = "".join(text.split()).lower()
    session = MatchSession("standard-transcript", _OPENING)
    moves = []
    pass_allowed = False
    for start in range(0, len(transcript), 2):
        token = transcript[start:start + 2]
        if token in ("pa", "ps") and pass_allowed:
            pass_allowed = False
            continue
        if re.fullmatch(r"[a-h][1-8]", token) is None:
            raise ValueError(f"Move {len(moves) + 1} ({token}): invalid coordinate or pass.")
        coordinate = (ord(token[0]) - ord("a"), int(token[1]) - 1)
        try:
            events = session.submit_move(coordinate)
        except ValueError as exc:
            raise ValueError(f"Move {len(moves) + 1} ({token}): {exc}") from exc
        moves.append(coordinate)
        pass_allowed = isinstance(events[-1], TurnPassed)
    return StudyDocument.from_moves(_OPENING, tuple(moves), name=name)


def format_standard_transcript(document: StudyDocument) -> str:
    """Export the original main line, with rule-induced passes implicit."""
    if not can_export_standard_transcript(document):
        raise ValueError("Standard transcript export requires the standard opening position.")
    return "".join(_standard_square(node.move) for node in document.mainline if node.move is not None)


def can_export_standard_transcript(document: StudyDocument) -> bool:
    return document.initial_position == _OPENING
