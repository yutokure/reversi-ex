"""Read standard transcripts, Egaroucid board strings and pinned game JSON."""

from dataclasses import dataclass
from datetime import date
import json
import re

from reversi_ex.application.match import MatchSession, TurnPassed
from reversi_ex.domain import (
    BoardTopology, Cell, Coordinate, Mode, Position, Victory, apply_move, count_discs, initial_position, resolve_turn,
)

from .document import StudyDocument
from .metadata import StudyMetadata

_STANDARD = BoardTopology(8, 8, bytes(64))
_OPENING = initial_position()
_EXTERNAL_CELLS = {
    **dict.fromkeys("bBxX0*", Cell.BLACK),
    **dict.fromkeys("wWoO1", Cell.WHITE),
    **dict.fromkeys("-.", Cell.EMPTY),
}
_GAME_FIELDS = {"date", "black_player", "white_player", "memo", "black_discs", "white_discs"}
_NODE_INTEGERS = {
    "board_player": (0, (1 << 64) - 1),
    "board_opponent": (0, (1 << 64) - 1),
    "player": (0, 1),
    "policy": (-1, 63),
    "next_policy": (-1, 63),
    "level": (-(1 << 31), (1 << 31) - 1),
    "value": (-(1 << 31), (1 << 31) - 1),
    "black_time_msec": (-(1 << 63), (1 << 63) - 1),
    "white_time_msec": (-(1 << 63), (1 << 63) - 1),
}
_NODE_FIELDS = {*_NODE_INTEGERS, "is_random_generated_position"}


@dataclass(frozen=True, slots=True)
class _EgaroucidNode:
    position: Position
    policy: int
    next_policy: int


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


def _unique_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate Egaroucid JSON key: {key!r}.")
        result[key] = value
    return result


def _read_game_metadata(record: dict) -> StudyMetadata:
    text = {key: record[key] for key in ("date", "black_player", "white_player", "memo")}
    if any(not isinstance(value, str) for value in text.values()):
        raise ValueError("Egaroucid date, players and memo must be text.")
    raw_date = text["date"]
    memo = text["memo"]
    played_on = None
    match = re.fullmatch(r"([0-9]{4})([-/])([0-9]{1,2})\2([0-9]{1,2})", raw_date.strip())
    if match is not None:
        try:
            played_on = date(int(match[1]), int(match[3]), int(match[4]))
        except ValueError:
            pass  # The pinned writer can preserve date text that has no calendar equivalent.
    if played_on is None and raw_date.strip():
        source_date = f"Egaroucid date: {raw_date}"
        memo = f"{memo}\n\n{source_date}" if memo else source_date
    return StudyMetadata(played_on, text["black_player"], text["white_player"], memo=memo)


def _read_egaroucid_node(count: int, node: object) -> _EgaroucidNode:
    if not isinstance(node, dict) or set(node) != _NODE_FIELDS:
        raise ValueError(f"Egaroucid position {count} does not match the pinned writer fields.")
    for key, (minimum, maximum) in _NODE_INTEGERS.items():
        value = node[key]
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError(f"Egaroucid position {count} has an invalid {key}.")
    if type(node["is_random_generated_position"]) is not bool:
        raise ValueError(f"Egaroucid position {count} has an invalid random position flag.")
    player, opponent = node["board_player"], node["board_opponent"]
    occupied = player | opponent
    if player & opponent or occupied.bit_count() != count:
        raise ValueError(f"Egaroucid position {count} has inconsistent disc bitboards.")
    turn = Cell.BLACK if node["player"] == 0 else Cell.WHITE
    black, white = (player, opponent) if turn is Cell.BLACK else (opponent, player)
    stones = bytes(
        Cell.BLACK if black & (1 << bit) else Cell.WHITE if white & (1 << bit) else Cell.EMPTY
        for bit in range(63, -1, -1)
    )
    return _EgaroucidNode(Position(_STANDARD, stones, turn), node["policy"], node["next_policy"])


def parse_egaroucid_game_json(text: str, *, name: str = "Egaroucid") -> StudyDocument:
    """Validate a single-line 8×8 export from the pinned GUI writer."""
    try:
        record = json.loads(text.removeprefix("\ufeff"), object_pairs_hook=_unique_json_keys)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("Invalid Egaroucid game JSON.") from exc
    if not isinstance(record, dict) or not _GAME_FIELDS <= record.keys():
        raise ValueError("The file does not match the Egaroucid game JSON fields.")
    metadata = _read_game_metadata(record)
    position_keys = record.keys() - _GAME_FIELDS
    if not position_keys or any(re.fullmatch(r"[4-9]|[1-5][0-9]|6[0-4]", key) is None for key in position_keys):
        raise ValueError("Egaroucid game JSON requires positions keyed by disc counts from 4 to 64.")
    counts = sorted(map(int, position_keys))
    if counts != list(range(counts[0], counts[-1] + 1)):
        raise ValueError("Egaroucid game contains a gap in its position history.")
    history = tuple(_read_egaroucid_node(count, record[str(count)]) for count in counts)
    if history[-1].next_policy != -1:
        raise ValueError("The final Egaroucid position must have no next move.")
    moves = []
    for index, (before, after) in enumerate(zip(history, history[1:]), 1):
        if before.next_policy < 0:
            raise ValueError(f"Move {index}: the previous Egaroucid position has no next move.")
        linear = 63 - before.next_policy
        move = linear % 8, linear // 8
        label = f"Move {index} ({_standard_square(move)})"
        turn = resolve_turn(before.position)
        if turn.result is not None or (index > 1 and turn.passed is not None):
            raise ValueError(f"{label}: Egaroucid history has an invalid turn.")
        try:
            placed, _ = apply_move(turn.position, move)
        except ValueError as exc:
            raise ValueError(f"{label}: illegal move.") from exc
        if after.policy != before.next_policy or after.position != resolve_turn(placed).position:
            raise ValueError(f"{label}: Egaroucid history does not match the replayed position.")
        moves.append(move)
    _check_game_counts(record, history[-1].position)
    return StudyDocument.from_moves(
        history[0].position, tuple(moves), name=name, mode=Mode.NORMAL, metadata=metadata,
    )


def _check_game_counts(record: dict, position: Position) -> None:
    scores = record["black_discs"], record["white_discs"]
    if any(type(score) is not int or not -1 <= score <= 64 for score in scores):
        raise ValueError("Egaroucid game has invalid final disc counts.")
    if scores == (-1, -1):
        return
    counts = count_discs(position)
    if resolve_turn(position).result is None or scores != (counts.black, counts.white):
        raise ValueError("Egaroucid supplied scores differ from the terminal board's actual disc counts.")
