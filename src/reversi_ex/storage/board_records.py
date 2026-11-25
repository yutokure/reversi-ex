"""Versioned, atomically written records for named sandbox boards."""

from dataclasses import dataclass
from pathlib import Path
from re import fullmatch
from uuid import uuid4

from reversi_ex.domain import Cell, Color, Coordinate, Victory
from reversi_ex.editor import DraftState, GenerationSource

from .json_files import read_json, write_json
from .legacy_board import legacy_board_size, parse_legacy_board, serialize_legacy_board

_SCHEMA_VERSION = 1
MAX_BOARD_NAME = 80


def _valid_id(record_id: object) -> bool:
    return isinstance(record_id, str) and fullmatch(r"[0-9a-f]{32}", record_id) is not None


def _color(value: object) -> Color:
    if value == "black":
        return Cell.BLACK
    if value == "white":
        return Cell.WHITE
    raise ValueError("Board color must be black or white.")


@dataclass(frozen=True, slots=True)
class BoardRecord:
    record_id: str
    name: str
    state: DraftState

    def __post_init__(self) -> None:
        _validate_identity(self.record_id, self.name)
        if not isinstance(self.state, DraftState):
            raise ValueError("A board record requires a draft state.")


def _validate_identity(record_id: str, name: str) -> None:
    if not _valid_id(record_id):
        raise ValueError("Invalid board record ID.")
    if (not isinstance(name, str) or not name.strip() or len(name) > MAX_BOARD_NAME or not name.isprintable()):
        raise ValueError(f"A board name must contain 1 to {MAX_BOARD_NAME} printable characters.")


def _check_header(value: object) -> None:
    if (not isinstance(value, dict) or value.get("type") != "board"
            or type(value.get("schema_version")) is not int or value["schema_version"] != _SCHEMA_VERSION):
        raise ValueError("Unknown board document type or schema version.")


def board_to_dict(record: BoardRecord) -> dict:
    state = record.state
    position = state.position
    generation = state.generation
    return {
        "type": "board", "schema_version": _SCHEMA_VERSION,
        "id": record.record_id, "name": record.name,
        "board": serialize_legacy_board(position),
        "side_to_move": position.side_to_move.name.lower(), "victory": position.victory.value,
        "player_color": state.player_color.name.lower(),
        "starting_color": state.starting_color.name.lower() if state.starting_color is not None else None,
        "generation": {"id": generation.generator_id, "version": generation.version, "seed": generation.seed}
        if generation is not None else None,
    }


def board_from_dict(value: object) -> BoardRecord:
    _check_header(value)
    try:
        source = value["generation"]
        generation = None
        if source is not None:
            if not isinstance(source, dict):
                raise ValueError("Invalid board generation source.")
            generation = GenerationSource(source["id"], source["version"], source["seed"])
        position = parse_legacy_board(
            value["board"], side_to_move=_color(value["side_to_move"]), victory=Victory(value["victory"]),
        )
        starting_color = value["starting_color"]
        state = DraftState(position, _color(value["player_color"]),
                           None if starting_color is None else _color(starting_color), generation)
        return BoardRecord(value["id"], value["name"], state)
    except KeyError as exc:
        raise ValueError(f"Missing board field {exc.args[0]!r}.") from exc


@dataclass(frozen=True, slots=True)
class BoardListing:
    records: tuple[BoardRecord, ...]
    unreadable: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class BoardSummary:
    record_id: str
    name: str
    victory: Victory
    size: Coordinate
    saved_at_ns: int


class BoardLibrary:
    """Store each named board separately so a bad record cannot hide its neighbors."""

    def __init__(self, directory: Path | str) -> None:
        self.directory = Path(directory)

    def _path(self, record_id: str) -> Path:
        if not _valid_id(record_id):
            raise ValueError("Invalid board record ID.")
        return self.directory / f"{record_id}.json"

    def save(self, name: str, state: DraftState, *, record_id: str | None = None) -> BoardRecord:
        if not isinstance(name, str):
            raise ValueError("A board name must be text.")
        record = BoardRecord(uuid4().hex if record_id is None else record_id, name.strip(), state)
        write_json(self._path(record.record_id), board_to_dict(record))
        return record

    def load(self, record_id: str) -> BoardRecord:
        record = board_from_dict(read_json(self._path(record_id)))
        if record.record_id != record_id:
            raise ValueError("Board record ID disagrees with the file name.")
        return record

    def listing(self) -> BoardListing:
        records = []
        unreadable = []
        for path in sorted(self.directory.glob("*.json")):
            try:
                records.append(self.load(path.stem))
            except (OSError, ValueError):
                unreadable.append(path.name)
        records.sort(key=lambda record: (record.name.casefold(), record.record_id))
        return BoardListing(tuple(records), tuple(unreadable))

    def summaries(self) -> tuple[tuple[BoardSummary, ...], int]:
        """Read names and rules without allocating a draft or topology per board."""
        summaries = []
        unreadable = 0
        for path in self.directory.glob("*.json"):
            try:
                value = read_json(path)
                _check_header(value)
                record_id, name = value["id"], value["name"]
                _validate_identity(record_id, name)
                if record_id != path.stem:
                    raise ValueError("Board record ID disagrees with the file name.")
                summaries.append(BoardSummary(record_id, name, Victory(value["victory"]),
                                              legacy_board_size(value["board"]), path.stat().st_mtime_ns))
            except (OSError, KeyError, ValueError):
                unreadable += 1
        return tuple(summaries), unreadable

    def delete(self, record_id: str) -> None:
        self._path(record_id).unlink()
